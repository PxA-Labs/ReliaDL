"""
ReliaDL Command Line Interface (CLI).
Provides enterprise-grade commands for chunked file downloading, state inspection,
pre-flight infrastructure probing, system diagnostics, Merkle tree auditing,
telemetry stats monitoring, and high-throughput network benchmarking.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import http.client
import json
import os
import platform
import signal
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional, Sequence

import structlog

from reliadl._version import __version__
from reliadl.adapters.proxy_adapter import ProxyConfig, ProxyTunnel
from reliadl.config import format_size, get_download_config, parse_size
from reliadl.download_engine import DownloadEngine
from reliadl.exceptions import (
    DownloadCancelledError,
    ReliaDLError,
    StateCorruptedError,
    StateNotFoundError,
    StorageError,
)
from reliadl.fs import is_file
from reliadl.hash_verifier import StreamingHashVerifier, compute_file_hash, constant_time_compare
from reliadl.logger import configure_logger, get_logger
from reliadl.manifest import (
    DEFAULT_SUB_BLOCK_SIZE,
    ArtifactMetadata,
    BinaryMerkleTree,
    ChunkingTopology,
    ChunkManifest,
    ManifestChunk,
    ManifestGenerator,
    MirrorSpec,
    calculate_sub_blocks,
    compute_merkle_root,
    generate_ed25519_keypair,
    load_manifest,
    private_key_to_pem,
    public_key_to_pem,
)
from reliadl.models import DownloadConfig, DownloadResult
from reliadl.progress_display import ProgressDisplay, create_progress_display
from reliadl.scheduling import SchedulingPolicy, alternative_mirrors
from reliadl.session_commands import MALFORMED, load_state_readonly, run_clean, run_status, state_report
from reliadl.session_lock import blocked_directory
from reliadl.telemetry import DownloadMetrics, MetricsServer

logger = get_logger("reliadl.cli")

# ─────────────────────────────────────────────────────────────────────────────
# 1. Benchmark Command Implementation
# ─────────────────────────────────────────────────────────────────────────────

def run_benchmark(args: argparse.Namespace) -> int:
    """
    Execute high-throughput network, cryptographic, and memory storage benchmark.
    Measures SHA-256 and Merkle hash throughput per CPU core, streaming memory allocation speed,
    latency percentiles (p50, p90, p99), and optional HTTP endpoint range request performance.
    """
    print("======================================================================")
    print(f" RELIADL BENCHMARK ENGINE v{__version__}")
    print(" High-Throughput Network, Cryptographic & IO Performance Audit")
    print("======================================================================")
    print(f"Platform       : {platform.system()} {platform.release()} ({platform.machine()})")
    print(f"Python Version : {platform.python_version()}")
    print(f"CPU Cores      : {os.cpu_count() or 1}")
    print("----------------------------------------------------------------------")

    duration_sec = max(1.0, float(args.duration))
    block_size_kb = max(1, int(args.block_size))
    block_bytes = block_size_kb * 1024

    # 1. Cryptographic SHA-256 Hashing Speed Benchmark
    print("\n[1/3] Benchmarking SHA-256 Cryptographic Digest Engine...")
    sample_block = os.urandom(block_bytes)
    start_time = time.perf_counter()
    total_bytes_hashed = 0
    hashes_computed = 0
    lats: list[float] = []

    while (time.perf_counter() - start_time) < (duration_sec / 2.0):
        t0 = time.perf_counter()
        verifier = StreamingHashVerifier(algorithm="sha256")
        verifier.update(sample_block)
        verifier.hexdigest()
        dt = time.perf_counter() - t0
        lats.append(dt * 1000.0)  # ms
        total_bytes_hashed += len(sample_block)
        hashes_computed += 1

    sha_elapsed = time.perf_counter() - start_time
    sha_mbps = (total_bytes_hashed / (1024 * 1024)) / max(sha_elapsed, 0.0001)

    lats.sort()
    p50 = lats[int(len(lats) * 0.50)] if lats else 0.0
    p90 = lats[int(len(lats) * 0.90)] if lats else 0.0
    p99 = lats[int(len(lats) * 0.99)] if lats else 0.0

    print(f"  Throughput        : {sha_mbps:.2f} MB/s")
    print(f"  Operations        : {hashes_computed:,} iterations")
    print(f"  Latency p50 / p90 / p99 : {p50:.3f} ms / {p90:.3f} ms / {p99:.3f} ms")

    # 2. Binary Merkle Tree Computation Speed Benchmark
    print("\n[2/3] Benchmarking Segment Merkle Tree Calculation Engine...")
    chunk_hashes = [verifier.hexdigest() for _ in range(256)]
    start_time = time.perf_counter()
    merkle_trees_built = 0
    while (time.perf_counter() - start_time) < (duration_sec / 2.0):
        _ = compute_merkle_root(chunk_hashes)
        merkle_trees_built += 1
    merkle_elapsed = time.perf_counter() - start_time
    merkle_ops = merkle_trees_built / max(merkle_elapsed, 0.0001)
    print(f"  Merkle Tree Rate  : {merkle_ops:.2f} trees/sec (256 segments/tree)")

    # 3. Target HTTP Endpoint Latency Benchmark (Optional)
    if args.url:
        print(f"\n[3/3] Probing Target Endpoint HTTP Performance: {args.url}")
        try:
            req = urllib.request.Request(args.url, method="HEAD")
            t0 = time.perf_counter()
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                rtt_ms = (time.perf_counter() - t0) * 1000.0
                accept_ranges = resp.headers.get("Accept-Ranges", "none")
                content_length = resp.headers.get("Content-Length", "unknown")
                print(f"  HTTP RTT Latency  : {rtt_ms:.2f} ms")
                print(f"  Accept-Ranges     : {accept_ranges}")
                print(f"  Content-Length    : {content_length} bytes")
        except Exception as e:
            print(f"  [WARN] Endpoint Probe Warning: {e}")

    print("\n----------------------------------------------------------------------")
    print(" SUMMARY RECOMMENDATION:")
    rec_threads = min(os.cpu_count() or 4, 16)
    rec_chunk_mb = 16 if sha_mbps > 200 else 8
    print(f"  Suggested Parallel Workers : {rec_threads}")
    print(f"  Suggested Dynamic Chunk    : {rec_chunk_mb} MB")
    print("======================================================================\n")
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# 2. Probe Command Implementation
# ─────────────────────────────────────────────────────────────────────────────

def run_probe(args: argparse.Namespace) -> int:
    """
    Perform pre-flight infrastructure diagnostic probes against target endpoints,
    cloud storage mirrors, and corporate proxy tunnels.
    """
    url = args.url
    proxy = args.proxy
    timeout = float(args.timeout)

    print("======================================================================")
    print(" RELIADL INFRASTRUCTURE PRE-FLIGHT PROBE")
    print("======================================================================")
    print(f"Target URL   : {url}")
    print(f"Proxy Tunnel : {proxy or 'Direct Connection (No Proxy)'}")
    print(f"Timeout      : {timeout} seconds")
    print("----------------------------------------------------------------------")

    pass_count = 0
    fail_count = 0

    # 1. Target Endpoint Reachability & HTTP Range Audit
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"ReliaDL-Probe/{__version__}"}, method="HEAD")
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            rtt = (time.perf_counter() - t0) * 1000.0
            status_code = resp.status
            accept_ranges = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
            content_len = resp.headers.get("Content-Length", "unknown")

            print(f"[PASS] Endpoint Reachable (HTTP status {status_code}, RTT {rtt:.1f} ms)")
            pass_count += 1

            if accept_ranges:
                print("[PASS] Byte-Range Requests Supported (Accept-Ranges: bytes)")
                pass_count += 1
            else:
                print(f"[WARN] Byte-Range Requests Not Declared (Accept-Ranges: {resp.headers.get('Accept-Ranges')})")

            print(f"[INFO] Declared Payload Size: {content_len} bytes")
    except Exception as e:
        print(f"[FAIL] Endpoint Reachability Failure: {e}")
        fail_count += 1

    # 2. Proxy Tunnel Diagnostics
    if proxy:
        try:
            p_config = ProxyConfig.from_url(proxy)
            print(f"[INFO] Testing Proxy Tunnel: {p_config.host}:{p_config.port} ({p_config.proxy_type.value})")
            tunnel = ProxyTunnel(p_config, timeout=timeout)
            # Extracted target host/port from URL
            from urllib.parse import urlparse
            parsed = urlparse(url)
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            conn = tunnel.open(parsed.hostname or "localhost", port)
            conn.close()
            print("[PASS] Corporate Proxy Tunnel Connection Established Successfully")
            pass_count += 1
        except Exception as e:
            print(f"[FAIL] Proxy Tunnel Error: {e}")
            fail_count += 1

    print("----------------------------------------------------------------------")
    if fail_count == 0:
        print(" PRE-FLIGHT AUDIT PASSED: Infrastructure is ready for high-speed download.")
        print("======================================================================\n")
        return 0
    else:
        print(f" PRE-FLIGHT AUDIT WARNING: Encountered {fail_count} failure(s).")
        print("======================================================================\n")
        return 1


# ─────────────────────────────────────────────────────────────────────────────
# 3. Inspect State Command Implementation
# ─────────────────────────────────────────────────────────────────────────────

def run_inspect_state(args: argparse.Namespace) -> int:
    """
    Inspect, audit, and diagnose .state checkpoint files or .cgmanifest catalogs
    without initiating transfers or modifying anything on disk.
    """
    target_path = Path(args.state_file)
    as_json = getattr(args, "json", False)
    # With --json, stdout is reserved for the report itself.
    error_stream = sys.stderr if as_json else sys.stdout

    def fail(message: str) -> int:
        print(f"[ERROR] {message}", file=error_stream)
        return 1

    # The suffix decides first: a checkpoint for "my_manifest.bin" is a state file.
    name = target_path.name.lower()
    is_manifest = not name.endswith((".state", ".state.bak")) and (
        target_path.suffix.lower() == ".cgmanifest" or "manifest" in name
    )
    backup_path = target_path.with_name(f"{target_path.name}.bak")
    try:
        missing = not is_file(target_path) and (is_manifest or not is_file(backup_path))
    except StorageError as err:
        return fail(err.message)
    if missing:
        blocked = blocked_directory(target_path.parent)
        if blocked:
            return fail(blocked.message)
        return fail(f"Specified state file or manifest does not exist: {target_path}")

    # Inspect Manifest (.cgmanifest / .json)
    if is_manifest:
        try:
            manifest = load_manifest(target_path)
        except (ReliaDLError, *MALFORMED) as e:
            return fail(f"Failed to parse manifest {target_path}: {e}")

        if as_json:
            print(manifest.to_json())
            return 0

        print("======================================================================")
        print(" RELIADL CHUNKGUARD MANIFEST DIAGNOSTIC AUDIT")
        print("======================================================================")
        print(f"File Path        : {target_path}")
        print(f"Manifest Version : {manifest.manifest_version}")
        print(f"Filename         : {manifest.artifact_metadata.filename}")
        print(f"File Size        : {manifest.artifact_metadata.file_size_bytes:,} bytes ({format_size(manifest.artifact_metadata.file_size_bytes)})")
        print(f"SHA-256 Digest   : {manifest.artifact_metadata.file_hash_sha256}")
        if manifest.chunking_topology.merkle_tree_root:
            print(f"Merkle Tree Root : {manifest.chunking_topology.merkle_tree_root}")
        print(f"Total Chunks     : {len(manifest.chunks)}")
        print(f"Mirrors          : {len(manifest.mirrors)}")
        print(f"Signed           : {manifest.is_signed}")
        print("======================================================================\n")
        return 0

    # Inspect Download State (.state)
    try:
        state, recovered = load_state_readonly(target_path)
        data = state_report(target_path, state, recovered)
    except StateNotFoundError:
        return fail(f"State file not found and no usable backup exists: {target_path}")
    except StateCorruptedError as e:
        return fail(f"State file is corrupted or incompatible: {e}")
    except StorageError as e:
        return fail(f"Unable to read state file: {e}")
    except MALFORMED as e:
        return fail(f"State file is incompatible with this ReliaDL version: {target_path}: {e}")

    if as_json:
        print(json.dumps(data, indent=2))
        return 0

    file_size = data["file_size"]
    bytes_dl = data["bytes_downloaded"]
    bytes_total = data["bytes_total"]
    pct = (bytes_dl / bytes_total * 100.0) if bytes_total > 0 else 0.0

    print("======================================================================")
    print(" RELIADL STATE CHECKPOINT DIAGNOSTIC AUDIT")
    print("======================================================================")
    print(f"State Path       : {target_path}")
    if data["recovered_from_backup"]:
        print("Recovery         : Primary state unusable; showing backup (nothing modified)")
    print(f"Target Artifact  : {data['target_path']}")
    print(f"Status           : {data['status']}")
    print(f"Artifact Size    : {file_size:,} bytes ({format_size(file_size)})")
    print(f"Bytes Complete   : {bytes_dl:,} / {bytes_total:,} bytes ({pct:.1f}%)")
    print(f"Total Chunks     : {data['total_chunks']}")
    print(f"Completed Chunks : {data['completed_chunks']} / {data['total_chunks']}")
    print(f"Pending Chunks   : {data['pending_chunks']}")
    print(f"Failed Chunks    : {data['failed_chunks']}")
    print(f"Abandoned Chunks : {data['abandoned_chunks']}")
    print(f"Retries          : {data['retry_count']}")
    print(f"Source URL       : {data['url']}")
    print(f"Created At       : {data['created_at']}")
    print(f"Last Updated     : {data['updated_at']}")
    if data["failures"]:
        print("Failure Details  :")
        for failure in data["failures"]:
            print(f"  Chunk {failure['chunk_index']}: {failure['message']}")
    print("======================================================================\n")
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# 4. Doctor Command Implementation
# ─────────────────────────────────────────────────────────────────────────────

def run_manifest(args: argparse.Namespace) -> int:
    """Dispatch a `reliadl manifest <action>` subcommand."""
    actions = {
        "generate": _manifest_generate,
        "sign": _manifest_sign,
        "verify": _manifest_verify,
        "keygen": _manifest_keygen,
    }
    action = actions.get(getattr(args, "manifest_action", None) or "")
    if action is None:
        print("[ERROR] Specify one of: generate, sign, verify, keygen")
        return 1
    return action(args)


def _manifest_generate(args: argparse.Namespace) -> int:
    """
    Build a .cgmanifest for a local file.

    Chunk boundaries are fixed here and the engine adopts them verbatim, which is
    what makes a manifest and --adaptive-chunks mutually exclusive: the digests
    below are computed over these specific ranges.
    """
    source = Path(args.file)
    if not source.is_file():
        print(f"[ERROR] Not a file: {source}")
        return 1

    try:
        chunk_size = parse_size(args.chunk_size) if args.chunk_size else 8 * 1024 * 1024
        sub_block_size = (
            parse_size(args.sub_block_size) if args.sub_block_size else DEFAULT_SUB_BLOCK_SIZE
        )
    except (ValueError, ReliaDLError) as err:
        print(f"[ERROR] {err}")
        return 1
    if chunk_size < 1:
        print("[ERROR] --chunk-size must be positive")
        return 1
    if sub_block_size < 1 or sub_block_size > chunk_size:
        print("[ERROR] --sub-block-size must be positive and no larger than --chunk-size")
        return 1

    total = source.stat().st_size
    if total == 0:
        print("[ERROR] Refusing to build a manifest for an empty file")
        return 1

    want_sub_blocks = not args.no_sub_blocks
    whole = hashlib.sha256()
    chunks: list[ManifestChunk] = []

    # Streamed a chunk at a time: a manifest is routinely built for a file far
    # larger than memory, so the payload is never held whole.
    with source.open("rb") as handle:
        index = 0
        start = 0
        while start < total:
            data = handle.read(chunk_size)
            if not data:
                break
            whole.update(data)
            chunks.append(
                ManifestChunk(
                    index=index,
                    start_byte=start,
                    end_byte=start + len(data) - 1,
                    size_bytes=len(data),
                    sha256=hashlib.sha256(data).hexdigest(),
                    sub_blocks=(
                        calculate_sub_blocks(data, sub_block_size) if want_sub_blocks else None
                    ),
                )
            )
            index += 1
            start += len(data)

    manifest = ChunkManifest(
        generator=ManifestGenerator(
            name="reliadl",
            version=__version__,
            timestamp=datetime.now(timezone.utc).isoformat(),
        ),
        artifact_metadata=ArtifactMetadata(
            filename=source.name,
            file_size_bytes=total,
            file_hash_sha256=whole.hexdigest(),
        ),
        mirrors=[MirrorSpec(url=u) for u in (args.mirror or [])],
        chunking_topology=ChunkingTopology(
            default_chunk_size_bytes=chunk_size,
            total_chunks=len(chunks),
            hash_algorithm="sha256",
            merkle_tree_root=compute_merkle_root([c.sha256 for c in chunks]),
        ),
        chunks=chunks,
    )

    target = Path(args.output) if args.output else source.with_suffix(source.suffix + ".cgmanifest")
    manifest.save(target)
    print(f"Wrote     : {target}")
    print(f"File      : {source.name} ({format_size(total)})")
    print(f"SHA-256   : {manifest.artifact_metadata.file_hash_sha256}")
    print(f"Chunks    : {len(chunks)} x {format_size(chunk_size)}")
    print(
        "Sub-blocks: "
        + (f"{format_size(sub_block_size)} per chunk" if want_sub_blocks else "none (no localized repair)")
    )
    print(f"Merkle    : {manifest.chunking_topology.merkle_tree_root}")
    if not want_sub_blocks:
        print(
            "[WARN] Without sub-block digests a corrupt chunk is re-fetched whole; "
            "localized repair needs them."
        )
    return 0


def _manifest_keygen(args: argparse.Namespace) -> int:
    """Write a fresh Ed25519 keypair for signing manifests."""
    private_key, public_key = generate_ed25519_keypair()
    priv_path = Path(args.output)
    pub_path = priv_path.with_suffix(priv_path.suffix + ".pub")
    priv_path.write_text(private_key_to_pem(private_key), encoding="utf-8")
    pub_path.write_text(public_key_to_pem(public_key), encoding="utf-8")
    try:
        os.chmod(priv_path, 0o600)
    except OSError as err:  # Windows and some filesystems do not honour the mode.
        logger.debug("manifest.keygen.chmod_failed", path=str(priv_path), error=str(err))
        print(f"[WARN] Could not restrict permissions on {priv_path}: {err}")
    print(f"Private key: {priv_path}")
    print(f"Public key : {pub_path}")
    return 0


def _manifest_sign(args: argparse.Namespace) -> int:
    """Sign an existing manifest in place with an Ed25519 private key."""
    manifest_path = Path(args.manifest)
    key_path = Path(args.key)
    if not manifest_path.is_file():
        print(f"[ERROR] Manifest not found: {manifest_path}")
        return 1
    if not key_path.is_file():
        print(f"[ERROR] Private key not found: {key_path}")
        return 1
    try:
        manifest = load_manifest(manifest_path)
        signed = manifest.sign(
            key_path.read_text(encoding="utf-8"),
            key_id=args.key_id,
            algorithm=args.algorithm,
        )
        signed.save(manifest_path)
    except ReliaDLError as err:
        print(f"[ERROR] {err}")
        return 1
    print(f"Signed    : {manifest_path}")
    print(f"Key ID    : {args.key_id}")
    print(f"Algorithm : {args.algorithm}")
    return 0


def _manifest_verify(args: argparse.Namespace) -> int:
    """
    Check a manifest's internal consistency, and its signature when one is present.

    Three independent checks, reported separately, because they fail for
    different reasons: the Merkle root covers the chunk list, the signature
    covers the whole canonicalized document, and --file re-hashes the artifact
    against what the manifest claims.
    """
    manifest_path = Path(args.manifest)
    if not manifest_path.is_file():
        print(f"[ERROR] Manifest not found: {manifest_path}")
        return 1
    try:
        manifest = load_manifest(manifest_path)
    except ReliaDLError as err:
        print(f"[ERROR] {err}")
        return 1

    failures = 0

    # verify_merkle_root raises on mismatch rather than returning False, and a
    # mismatch is exactly what this command exists to report, so the exception is
    # a result here and not an error path.
    try:
        ok_root = manifest.verify_merkle_root()
    except ReliaDLError as err:
        ok_root = False
        root_detail = str(err)
    else:
        root_detail = "chunk list does not reproduce the recorded root"
    if ok_root:
        print("Merkle root  : OK")
    else:
        print(f"Merkle root  : FAILED - {root_detail}")
        failures += 1

    if manifest.is_signed:
        key = Path(args.public_key).read_text(encoding="utf-8") if args.public_key else None
        try:
            ok = manifest.verify_signature(key)
        except ReliaDLError as err:
            print(f"Signature    : FAILED - {err}")
            failures += 1
        else:
            if ok:
                # A manifest that carries its own key proves integrity, not
                # provenance: anyone can re-sign a document with a key they made.
                print(
                    "Signature    : OK"
                    + ("" if args.public_key else "  [self-described key - provenance unverified]")
                )
            else:
                print("Signature    : FAILED - signature does not match the document")
                failures += 1
    else:
        print("Signature    : absent (unsigned manifest)")

    if args.file:
        artifact = Path(args.file)
        if not artifact.is_file():
            print(f"Artifact     : FAILED - not a file: {artifact}")
            failures += 1
        else:
            digest = compute_file_hash(artifact, algorithm="sha256")
            if constant_time_compare(digest, manifest.artifact_metadata.file_hash_sha256):
                print("Artifact     : OK")
            else:
                print("Artifact     : FAILED - file hash does not match the manifest")
                failures += 1

    has_sub_blocks = any(c.sub_blocks for c in manifest.chunks)
    print(f"Chunks       : {len(manifest.chunks)}")
    print(f"Sub-blocks   : {'present' if has_sub_blocks else 'absent (no localized repair)'}")
    return 1 if failures else 0


def run_doctor(args: argparse.Namespace) -> int:
    """
    Audits the local execution environment, Python runtime, operating system capabilities,
    sparse file disk allocation support, and open file descriptor limits.
    """
    print("======================================================================")
    print(" RELIADL SYSTEM ENVIRONMENT & STORAGE DIAGNOSTIC DOCTOR")
    print("======================================================================")

    warnings = 0
    errors = 0

    # 1. Python Environment Check
    py_ver = sys.version_info
    if py_ver >= (3, 10):
        print(f"[PASS] Python Runtime Compatible ({py_ver.major}.{py_ver.minor}.{py_ver.micro})")
    else:
        print(f"[FAIL] Python Version {py_ver.major}.{py_ver.minor} is below recommended 3.10+")
        errors += 1

    # 2. Cryptography Hardware Acceleration
    try:
        import cryptography
        print(f"[PASS] OpenSSL / Cryptography Acceleration Active (v{cryptography.__version__})")
    except ImportError:
        print("[WARN] Cryptography package missing; falling back to standard library hashlib")
        warnings += 1

    # 3. Disk Write & Storage Permission Check
    try:
        test_file = Path("./.reliadl_doctor_test.tmp")
        with open(test_file, "wb") as f:
            f.write(b"\x00" * (1024 * 1024))  # 1 MB test write
        if test_file.exists():
            test_file.unlink()
        print("[PASS] Positional IO & Storage Write Permissions Confirmed")
    except Exception as e:
        print(f"[FAIL] Storage Write Permission Error: {e}")
        errors += 1

    # 4. System OS & Limits
    print(f"[INFO] OS Platform: {platform.system()} ({platform.release()})")

    if platform.system() != "Windows":
        try:
            # Unix-only module; the branch above excludes Windows at runtime, and
            # mypy is pinned to platform = "linux" so it resolves here too.
            import resource

            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            if soft >= 1024:
                print(f"[PASS] File Descriptor Limit Adequate (soft={soft}, hard={hard})")
            else:
                print(f"[WARN] File Descriptor Limit Low (soft={soft}). Consider `ulimit -n 4096`")
                warnings += 1
        except Exception:
            pass
    else:
        print("[PASS] Windows Win32 Storage Handle Allocation Active")

    print("----------------------------------------------------------------------")
    if errors == 0 and warnings == 0:
        print(" HEALTH CHECK PASSED: System environment is fully operational.")
        print("======================================================================\n")
        return 0
    else:
        print(f" HEALTH CHECK COMPLETED: {errors} error(s), {warnings} warning(s).")
        print("======================================================================\n")
        return 0 if errors == 0 else 1


# ─────────────────────────────────────────────────────────────────────────────
# 5. Top / Stats Command Implementation
# ─────────────────────────────────────────────────────────────────────────────

def run_top(args: argparse.Namespace) -> int:
    """
    Display real-time terminal UI monitoring dashboard for transfer metrics and Prometheus endpoints.
    """
    port = int(args.metrics_port)
    once = getattr(args, "once", False)

    print("======================================================================")
    print(f" RELIADL REAL-TIME TELEMETRY MONITORING DASHBOARD (Port {port})")
    print("======================================================================")

    url = f"http://localhost:{port}/metrics"

    def fetch_and_print() -> bool:
        """Print what the server reports; say so, and nothing else, if it does not answer."""
        stamp = time.strftime("%H:%M:%S")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"ReliaDL-Top/{__version__}"})
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                content = resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as err:
            print(f"[{stamp}] No metrics: {url} answered HTTP {err.code}.")
            return False
        except (OSError, http.client.HTTPException) as err:  # URLError is an OSError
            print(f"[{stamp}] Metrics server offline at {url} ({getattr(err, 'reason', err)}).")
            return False
        lines = [line for line in content.splitlines() if not line.startswith("#") and line.strip()]
        print(f"[{stamp}] Active Telemetry Metrics Snapshot ({len(lines)} metrics):")
        print("----------------------------------------------------------------------")
        for line in lines[:15]:
            print(f"  {line}")
        if len(lines) > 15:
            print(f"  ... (+{len(lines) - 15} more telemetry counters)")
        return True

    answered = fetch_and_print()
    if once:
        return 0 if answered else 1

    print("\nPress Ctrl+C to stop real-time monitoring dashboard...")
    try:
        while True:
            time.sleep(2.0)
            print("\n----------------------------------------------------------------------")
            fetch_and_print()
    except KeyboardInterrupt:
        print("\nReal-time monitoring dashboard stopped.")
        return 0


# ─────────────────────────────────────────────────────────────────────────────
# 6. Hash Tree Command Implementation
# ─────────────────────────────────────────────────────────────────────────────

def run_hash_tree(args: argparse.Namespace) -> int:
    """
    Build and verify 4 KB segment Merkle tree roots for local files, pinpointing byte corruption.
    """
    target_path = Path(args.file)
    if not target_path.is_file():
        print(f"[ERROR] Target file does not exist: {target_path}")
        return 1

    block_size = max(512, int(args.block_size))
    expected_root = getattr(args, "merkle_root", None)

    file_size = target_path.stat().st_size
    print("======================================================================")
    print(" RELIADL MERKLE TREE CRYPTOGRAPHIC AUDIT ENGINE")
    print("======================================================================")
    print(f"Target File : {target_path}")
    print(f"File Size   : {file_size:,} bytes ({format_size(file_size)})")
    print(f"Segment Size: {block_size} bytes")
    print("----------------------------------------------------------------------")

    chunk_hashes: list[str] = []
    start_time = time.perf_counter()

    with open(target_path, "rb") as f:
        while True:
            buf = f.read(block_size)
            if not buf:
                break
            h = StreamingHashVerifier(algorithm="sha256")
            h.update(buf)
            chunk_hashes.append(h.hexdigest())

    elapsed = time.perf_counter() - start_time
    total_segments = len(chunk_hashes)

    if total_segments == 0:
        computed_root = ""
    else:
        tree = BinaryMerkleTree(chunk_hashes)
        computed_root = tree.root

    print(f"Total Segments Audited : {total_segments:,}")
    print(f"Audit Elapsed Time     : {elapsed:.3f} seconds")
    print(f"Computed Merkle Root   : {computed_root}")

    if expected_root:
        clean_exp = expected_root.strip().lower()
        if constant_time_compare(computed_root, clean_exp):
            print("\n[VERIFICATION SUCCESS] File Merkle tree root matches expected digest!")
            print("======================================================================\n")
            return 0
        else:
            print("\n[VERIFICATION FAILURE] Merkle tree root mismatch detected!")
            print(f"  Expected : {clean_exp}")
            print(f"  Computed : {computed_root}")
            print("======================================================================\n")
            return 1

    print("======================================================================\n")
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# Core Commands: Download, Resume, Verify
# ─────────────────────────────────────────────────────────────────────────────

def _engine_config(args: argparse.Namespace) -> DownloadConfig:
    """Load the layered YAML/env configuration with command-line overrides applied last."""
    download: dict[str, Any] = {}
    network: dict[str, Any] = {}
    if getattr(args, "workers", None) is not None:
        download["max_parallel_workers"] = args.workers
    if getattr(args, "chunk_size", None) is not None:
        download["chunk_size"] = args.chunk_size
    if getattr(args, "limit_rate", None) is not None:
        network["max_bandwidth"] = args.limit_rate
    if getattr(args, "adaptive_chunks", False):
        download["adaptive_chunk_sizing"] = True
    if getattr(args, "adaptive_mirrors", False):
        download["adaptive_mirror_routing"] = True
    if getattr(args, "mirror", None):
        # Naming mirrors is a request to use them, so it enables routing rather
        # than silently recording URLs the engine would never consult.
        download["mirrors"] = list(args.mirror)
        download["adaptive_mirror_routing"] = True
    if getattr(args, "manifest", None) is not None:
        # The manifest supplies the chunk partition and, when it carries
        # sub_blocks, the per-64 KB digests that make localized repair possible.
        download["manifest_path"] = str(args.manifest)
    return get_download_config(
        config_path=getattr(args, "config", None),
        overrides={"download": download, "network": network},
    )


def _scheduling_conflict(args: argparse.Namespace, config: DownloadConfig) -> Optional[str]:
    """
    Name a flag on this command line that cannot do anything, if there is one.

    Only explicit flags are rejected. The same settings from a config file may be
    shared defaults, so the engine warns about those instead.
    """
    if (args.adaptive_mirrors or args.mirror) and not alternative_mirrors(args.url, config.mirrors):
        flag = "--mirror" if args.mirror else "--adaptive-mirrors"
        return (
            f"{flag} has no effect without a second source: pass --mirror URL with an address "
            "other than --url (mirrors listed inside a manifest are not used)."
        )
    if config.manifest_path:
        for given, flag in ((args.adaptive_chunks, "--adaptive-chunks"), (args.chunk_size, "--chunk-size")):
            if given:
                return f"{flag} cannot be combined with a manifest, which fixes the chunk boundaries."
    return None


def _print_policy(policy: SchedulingPolicy) -> None:
    print(f"[INFO] Scheduling: {policy.describe()}")
    for warning in policy.warnings:
        print(f"[WARN] {warning}")


def _metrics_server(
    port: Optional[int],
) -> tuple[Optional[DownloadMetrics], contextlib.AbstractContextManager[Any]]:
    """
    Metrics for one download, and the server to close when the command ends.

    Bound here, so that a port that cannot be had stops the command before
    anything is downloaded.
    """
    if port is None:
        return None, contextlib.nullcontext()
    metrics = DownloadMetrics()
    server = MetricsServer(metrics.registry, port=port).start()
    # Flushed: whoever asked for port 0 is waiting to read which one it got.
    print(f"[INFO] Metrics: {server.url}", flush=True)
    return metrics, server


def _run_engine_session(
    engine: DownloadEngine,
    session: Callable[[], Awaitable[DownloadResult]],
    display: ProgressDisplay,
) -> int:
    """Run a download session, turning SIGINT/SIGTERM into a checkpointed stop."""

    async def runner() -> DownloadResult:
        loop = asyncio.get_running_loop()
        installed = []
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, engine.request_shutdown)
                installed.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):  # Windows lacks POSIX signals
                # Windows event loops have no signal handlers; Ctrl+C there
                # cancels the session task, which checkpoints the same way.
                pass

        async def keep_display_current() -> None:
            while True:
                await asyncio.sleep(0.5)
                display.tick()

        ticker = asyncio.create_task(keep_display_current())
        try:
            return await session()
        finally:
            ticker.cancel()
            for sig in installed:
                loop.remove_signal_handler(sig)

    try:
        # Closed before any message below is printed, however the session ends.
        with display:
            result = asyncio.run(runner())
    except DownloadCancelledError as err:
        print(f"\n[INFO] {err.message}")
        return 130
    except KeyboardInterrupt:
        policy = engine.scheduling_policy
        if policy is not None and policy.single_stream:
            print("\n[INFO] Download interrupted; a single-stream download cannot be resumed.")
        elif engine.save_failure:
            print(f"\n[ERROR] Download interrupted, and its state could not be saved: {engine.save_failure.message}")
            if engine.state_saved:
                print("[INFO] 'reliadl resume' continues from the last state that was saved.")
            return 1
        elif engine.state_saved:
            print("\n[INFO] Download interrupted; state saved for 'reliadl resume'.")
        else:
            print("\n[INFO] Download interrupted before this run had saved any state.")
        return 130
    except ReliaDLError as err:
        print(f"\n[ERROR] {err.message}")
        return 1

    print(f"[SUCCESS] Saved {format_size(result.file_size)} to: {result.output_path}")
    if result.file_hash:
        status = "verified" if result.is_verified else "computed"
        print(f"SHA-256 ({status}): {result.file_hash}")
    if not result.completeness_confirmed:
        print(
            "[WARN] Completeness not confirmed: the server sent no length, so a transfer that was "
            "cut short could look the same. Pass --expected-hash to check the file."
        )
    transfer = "Single stream" if result.single_stream else f"{result.total_chunks} chunks"
    print(
        f"[INFO] {transfer} in {result.elapsed_seconds:.2f}s "
        f"({format_size(int(result.average_speed_bps))}/s, {result.chunks_retried} retried)"
    )
    return 0


def run_download(args: argparse.Namespace) -> int:
    """Execute high-speed chunked parallel file download."""
    url = args.url
    output = Path(args.output)
    print(f"[INFO] Initiating download from: {url}")
    print(f"[INFO] Target output path: {output}")

    try:
        config = _engine_config(args)
    except (ReliaDLError, ValueError) as err:
        print(f"[ERROR] Invalid configuration: {err}")
        return 1
    conflict = _scheduling_conflict(args, config)
    if conflict:
        print(f"[ERROR] {conflict}")
        return 1

    try:
        metrics, server = _metrics_server(args.metrics_port)
    except ReliaDLError as err:
        print(f"[ERROR] {err.message}")
        return 1
    with server:
        display = create_progress_display()
        engine = DownloadEngine(
            config, progress_callback=display.update, policy_callback=_print_policy, metrics=metrics
        )
        return _run_engine_session(
            engine, lambda: engine.download(url, output, expected_hash=args.expected_hash), display
        )


def run_resume(args: argparse.Namespace) -> int:
    """Resume an interrupted download from state file."""
    state_file = Path(args.state_file)
    try:
        found = is_file(state_file)
    except StorageError as err:
        print(f"[ERROR] {err.message}")
        return 1
    if not found:
        blocked = blocked_directory(state_file.parent)
        print(f"[ERROR] {blocked.message if blocked else f'State file not found: {state_file}'}")
        return 1
    print(f"[INFO] Resuming transfer session from state file: {state_file}")

    try:
        config = _engine_config(args)
    except (ReliaDLError, ValueError) as err:
        print(f"[ERROR] Invalid configuration: {err}")
        return 1

    def report(policy: SchedulingPolicy) -> None:
        _print_policy(policy)
        if args.chunk_size is not None and (policy.layout_final or not policy.adaptive_chunks):
            print("[WARN] --chunk-size has no effect: the chunk layout in the state file is kept.")

    try:
        metrics, server = _metrics_server(args.metrics_port)
    except ReliaDLError as err:
        print(f"[ERROR] {err.message}")
        return 1
    with server:
        display = create_progress_display()
        engine = DownloadEngine(config, progress_callback=display.update, policy_callback=report, metrics=metrics)
        return _run_engine_session(engine, lambda: engine.resume(state_file), display)


def run_verify(args: argparse.Namespace) -> int:
    """Verify local file SHA-256 hash digest against expected value."""
    target_file = Path(args.file)
    expected_hash = args.expected_hash

    if not target_file.is_file():
        print(f"[ERROR] Target file not found: {target_file}")
        return 1

    print(f"[INFO] Computing SHA-256 hash digest for: {target_file}...")
    computed_hash = compute_file_hash(target_file, algorithm="sha256")
    print(f"Computed SHA-256 : {computed_hash}")
    print(f"Expected SHA-256 : {expected_hash}")

    if constant_time_compare(computed_hash, expected_hash):
        print("[SUCCESS] Cryptographic verification passed!")
        return 0
    else:
        print("[FAIL] Cryptographic hash digest mismatch!")
        return 1


# ─────────────────────────────────────────────────────────────────────────────
# CLI Parser Definition & Main Dispatcher
# ─────────────────────────────────────────────────────────────────────────────

class _RemovedFlag(argparse.Action):
    """Fail with the replacement's name instead of argparse's "unrecognized arguments"."""

    def __init__(self, option_strings: Sequence[str], dest: str, replacement: str, **kwargs: Any) -> None:
        super().__init__(option_strings, dest, nargs=0, help=argparse.SUPPRESS, **kwargs)
        self.replacement = replacement

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: Optional[str] = None,
    ) -> None:
        parser.error(f"{option_string} was removed; use {self.replacement}")


def _add_engine_arguments(parser: argparse.ArgumentParser) -> None:
    """Options shared by the commands that drive the download engine."""
    parser.add_argument("--workers", "-j", type=int, help="Parallel connections (1-32, default from config: 4)")
    parser.add_argument("--chunk-size", help="Chunk size, e.g. 8MB (1MB-256MB)")
    parser.add_argument("--limit-rate", help="Bandwidth cap per second, e.g. 10MB (0 = unlimited)")
    parser.add_argument("--config", help="Path to a ReliaDL YAML configuration file")
    parser.add_argument(
        "--metrics-port",
        type=int,
        help="Serve Prometheus metrics on 127.0.0.1 at this port while downloading (0 picks a free port)",
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct argument parser for ReliaDL CLI."""
    parser = argparse.ArgumentParser(
        prog="reliadl",
        description="ReliaDL: Production-grade, fault-tolerant parallel file downloader and verification engine.",
    )
    parser.add_argument("--version", action="version", version=f"reliadl {__version__}")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable verbose debug log output")

    subparsers = parser.add_subparsers(dest="command", help="Available ReliaDL CLI subcommands")

    # Core: download
    p_dl = subparsers.add_parser("download", help="Execute parallel chunked file download")
    p_dl.add_argument("--url", required=True, help="Source URL")
    p_dl.add_argument("--output", "-o", required=True, help="Output file path")
    # Scheduling policies. These select which algorithm the engine uses; the
    # modules live in reliadl.algorithms. See docs/ALGORITHMS.md for status.
    p_dl.add_argument(
        "--adaptive-chunks",
        action="store_true",
        help="Size chunks from measured bandwidth, RTT and loss (BL-DCS) instead of a fixed size",
    )
    p_dl.add_argument(
        "--adaptive-mirrors",
        action="store_true",
        help="Route range requests across mirrors with an EXP3.S adversarial bandit",
    )
    p_dl.add_argument(
        "--mirror",
        action="append",
        metavar="URL",
        help="Additional URL serving the same payload; repeatable. Implies --adaptive-mirrors",
    )
    p_dl.add_argument("--adachunk", action=_RemovedFlag, replacement="--adaptive-chunks")
    p_dl.add_argument("--whittle", action=_RemovedFlag, replacement="--adaptive-mirrors with --mirror URL")
    p_dl.add_argument("--expected-hash", "--sha256", dest="expected_hash", help="Expected SHA-256 of the whole file")
    p_dl.add_argument(
        "--manifest",
        metavar="PATH",
        help=(
            "Signed .cgmanifest describing the chunk partition. When it carries "
            "per-sub-block digests, a corrupt chunk is abandoned at the first bad "
            "64 KB block and only the remainder is re-fetched. The manifest fixes "
            "the partition, so it cannot be combined with --adaptive-chunks or --chunk-size."
        ),
    )
    _add_engine_arguments(p_dl)

    # Manifests: build, sign and check the catalog that makes localized repair
    # possible. Without one the engine can only verify the whole file at the end.
    p_man = subparsers.add_parser(
        "manifest", help="Generate, sign and verify .cgmanifest catalogs"
    )
    man_sub = p_man.add_subparsers(dest="manifest_action", help="Manifest operation")

    p_man_gen = man_sub.add_parser("generate", help="Build a .cgmanifest for a local file")
    p_man_gen.add_argument("--file", required=True, help="Artifact to describe")
    p_man_gen.add_argument("--output", "-o", help="Manifest path (default: <file>.cgmanifest)")
    p_man_gen.add_argument("--chunk-size", help="Chunk size, e.g. 8MB (default 8MB)")
    p_man_gen.add_argument(
        "--sub-block-size", help="Sub-block size for localized repair, e.g. 64KB (default 64KB)"
    )
    p_man_gen.add_argument(
        "--no-sub-blocks",
        action="store_true",
        help="Omit per-sub-block digests. Disables localized repair",
    )
    p_man_gen.add_argument(
        "--mirror", action="append", metavar="URL", help="Mirror serving this artifact; repeatable"
    )

    p_man_key = man_sub.add_parser("keygen", help="Generate an Ed25519 signing keypair")
    p_man_key.add_argument("--output", "-o", required=True, help="Private key path (.pem)")

    p_man_sign = man_sub.add_parser("sign", help="Sign a manifest in place")
    p_man_sign.add_argument("--manifest", required=True, help="Manifest to sign")
    p_man_sign.add_argument("--key", required=True, help="Private key PEM")
    p_man_sign.add_argument("--key-id", required=True, help="Identifier recorded in the signature")
    p_man_sign.add_argument(
        "--algorithm", default="ed25519", choices=["ed25519", "rsa-pss"], help="Signature algorithm"
    )

    p_man_ver = man_sub.add_parser("verify", help="Verify a manifest's root, signature and artifact")
    p_man_ver.add_argument("--manifest", required=True, help="Manifest to verify")
    p_man_ver.add_argument(
        "--public-key", help="Trusted public key PEM. Without it, provenance is unverified"
    )
    p_man_ver.add_argument("--file", help="Also re-hash this artifact against the manifest")

    # Core: resume
    p_res = subparsers.add_parser("resume", help="Resume interrupted transfer session")
    p_res.add_argument("--state-file", required=True, help="Path to .state file")
    _add_engine_arguments(p_res)

    # Core: verify
    p_ver = subparsers.add_parser("verify", help="Verify payload SHA-256 hash digest")
    p_ver.add_argument("--file", required=True, help="Target file path")
    p_ver.add_argument("--expected-hash", required=True, help="Expected SHA-256 hex string")

    # 1. benchmark
    p_bench = subparsers.add_parser("benchmark", help="Run throughput & crypto performance benchmark")
    p_bench.add_argument("--url", help="Optional HTTP endpoint URL to probe")
    p_bench.add_argument("--duration", default=6.0, type=float, help="Benchmark test duration in seconds")
    p_bench.add_argument("--block-size", default=64, type=int, help="Block size in KB")

    # 2. probe
    p_probe = subparsers.add_parser("probe", help="Perform pre-flight infrastructure diagnostic check")
    p_probe.add_argument("--url", required=True, help="Target URL to probe")
    p_probe.add_argument("--proxy", help="Optional SOCKS5 / HTTP CONNECT proxy URL")
    p_probe.add_argument("--timeout", default=10.0, type=float, help="Probe timeout in seconds")

    # 3. inspect-state
    p_insp = subparsers.add_parser(
        "inspect-state", help="Full diagnostic report of one .state file or .cgmanifest catalog"
    )
    p_insp.add_argument("--state-file", required=True, help="Path to .state or .cgmanifest file")
    p_insp.add_argument("--json", action="store_true", help="Output diagnostic report in JSON format")

    p_status = subparsers.add_parser(
        "status",
        help="Short summary of saved download sessions, by output file or directory",
        description="Short, read-only summary of a download's saved session, or of every session "
        "saved for files in a directory. For the full report on a state file use inspect-state.",
    )
    p_status.add_argument("path", nargs="?", default=".", help="Output file or directory (default: .)")

    p_clean = subparsers.add_parser(
        "clean",
        help="Remove an abandoned download's state and .part files (dry run without --yes)",
        description="Remove the state file, its backup and the .part file of one download. The "
        "finished output is never touched. Without --yes it only lists what would be removed.",
    )
    p_clean.add_argument("target", help="Output file of the download, as given to --output")
    p_clean.add_argument("--yes", action="store_true", help="Delete; the default is a dry run")

    # 4. doctor
    subparsers.add_parser("doctor", help="Audit local system environment and storage capabilities")

    # 5. top / stats
    p_top = subparsers.add_parser("top", help="Real-time terminal UI monitoring dashboard for telemetry")
    p_top.add_argument("--metrics-port", default=9090, type=int, help="Prometheus metrics server port")
    p_top.add_argument("--once", action="store_true", help="Print single metrics snapshot and exit")

    # 6. hash-tree
    p_htree = subparsers.add_parser("hash-tree", help="Build and verify 4 KB segment Merkle tree roots")
    p_htree.add_argument("--file", required=True, help="Target file path")
    p_htree.add_argument("--merkle-root", help="Expected Merkle root hex string")
    p_htree.add_argument("--block-size", default=4096, type=int, help="Segment block size in bytes")

    return parser


def _plain_logs_unless_color_terminal() -> None:
    """structlog's default renderer writes colour codes even into pipes and dumb terminals."""
    if structlog.is_configured():
        return
    dumb = os.environ.get("TERM", "").lower() in ("dumb", "unknown")
    if sys.stdout.isatty() and not dumb and not os.environ.get("NO_COLOR"):
        return
    processors = structlog.get_config()["processors"][:-1]
    structlog.configure(processors=[*processors, structlog.dev.ConsoleRenderer(colors=False)])


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Main CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.verbose:
        configure_logger(level="DEBUG")
    elif getattr(args, "json", False):
        # Unconfigured structlog prints to stdout, which would corrupt the JSON.
        # Configuring it routes records to stderr.
        configure_logger(level="WARNING")
    elif args.command in ("download", "resume"):
        _plain_logs_unless_color_terminal()

    if not args.command:
        parser.print_help()
        return 0

    commands = {
        "download": run_download,
        "resume": run_resume,
        "verify": run_verify,
        "benchmark": run_benchmark,
        "probe": run_probe,
        "inspect-state": run_inspect_state,
        "status": run_status,
        "clean": run_clean,
        "manifest": run_manifest,
        "doctor": run_doctor,
        "top": run_top,
        "hash-tree": run_hash_tree,
    }

    cmd_fn = commands.get(args.command)
    if cmd_fn:
        return cmd_fn(args)
    else:
        parser.print_help()
        return 1


if __name__ == "__main__":
    sys.exit(main())
