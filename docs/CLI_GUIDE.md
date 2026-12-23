# Command Line Interface (CLI) Guide — ReliaDL

> **Audience**: Systems Administrators, DevOps Engineers, and End Users  
> **Target Version**: ReliaDL v0.3.0+  

---

## 1. Overview & Executable Binary Setup

ReliaDL provides an enterprise-grade Command Line Interface (CLI) designed for parallel high-throughput chunked file downloads, network probing, state diagnostic inspection, host environment audits, telemetry monitoring, and Merkle tree segment verification.

### Invocation Modes

After installing ReliaDL via `pip install reliadl`, the CLI can be invoked in two ways:

1. **Standalone Binary Script** (Recommended):
   ```bash
   reliadl <subcommand> [options]
   ```

2. **Python Module Execution**:
   ```bash
   python -m reliadl.cli <subcommand> [options]
   # or
   python -m reliadl.main <subcommand> [options]
   ```

---

## 2. Global Options & Flags

Global options apply across all CLI subcommands:

| Flag | Short | Description |
|---|---|---|
| `--version` | | Display installed ReliaDL software version string and exit |
| `--verbose` | `-v` | Enable verbose DEBUG level logging output |
| `--help` | `-h` | Display usage instructions and available subcommands |

Example:
```bash
reliadl --version
# Output: reliadl 0.4.0

reliadl --verbose doctor
```

---

## 3. Core Transfer Commands

### 3.1 `download` — Execute Parallel Chunked File Transfer

Initiates a parallel chunked file download, with optional adaptive chunk sizing and adaptive mirror routing.

**Syntax**:
```bash
reliadl download --url URL --output OUTPUT_PATH [OPTIONS]
```

**Parameters**:

| Parameter | Required | Description |
|---|---|---|
| `--url` | Yes | Source HTTP/HTTPS URL of target payload |
| `--output`, `-o` | Yes | Target destination file path |
| `--adaptive-chunks` | No | Size chunks from measured bandwidth, RTT and loss (BL-DCS) instead of a fixed size |
| `--adaptive-mirrors` | No | Route range requests across mirrors with an EXP3.S adversarial bandit; needs at least one mirror from `--mirror` or `download.mirrors` |
| `--mirror` | No | Another URL serving the same payload; repeatable. Implies `--adaptive-mirrors` |
| `--manifest` | No | `.cgmanifest` that fixes the chunk partition and supplies the digests |
| `--expected-hash`, `--sha256` | No | Expected SHA-256 of the whole file; the download fails if it does not match |
| `--workers`, `-j` | No | Parallel connections, 1–32 (default: `download.max_parallel_workers`, 4) |
| `--chunk-size` | No | Chunk size such as `8MB`, 1MB–256MB (default: `download.chunk_size`) |
| `--limit-rate` | No | Bandwidth cap per second such as `10MB`; `0` is unlimited. |
| `--config` | No | Path to a ReliaDL YAML configuration file |

**How it works**: the server is probed with `HEAD` (or a one-byte range `GET` if `HEAD` is refused) for its size, `Accept-Ranges`, and `ETag`; a length of zero from `HEAD` is confirmed with a `GET`. The file is split into chunks, and a pool of workers fetches them concurrently with `Range` requests, retrying transient failures (timeouts, resets, 429, 5xx) with exponential backoff. A redirect loop is not retried, and a range sent with a `Content-Encoding` other than `identity` is refused. Bytes are written straight into a pre-allocated `<output>.part` file and each chunk is SHA-256 hashed as it streams. Periodically, and when it stops, the session is checkpointed to `.ReliaDL/<name>.state` next to the output. When all chunks are done the whole file is hashed and `<output>.part` is renamed to the output path. If the file cannot then be hashed or renamed (for example, on Windows while the existing output is open in another program), the command exits with status `1`, keeps `<output>.part` and the state file, and prints the `resume` command, which finishes without downloading the chunks again.

**Servers without byte ranges**: when the probe finds no range support or no file size, or the server advertises ranges but answers the first ones with the whole file, the download falls back to one plain `GET` from `--url`. A `[WARN]` line says so. In this mode:

- The file is hashed as it arrives and checked against `--expected-hash`. A manifest is used only for its size and whole-file SHA-256; a corrupt block cannot be located or repaired.
- Mirrors, adaptive sizing, `--workers` and `--chunk-size` do not apply. `--limit-rate` does.
- Nothing can be resumed. Transient failures, including a transfer shorter than its `Content-Length`, are retried from byte zero up to `retry.max_attempts` times in all. A failed or interrupted download removes its `.part` file and writes no state file, except when only the final rename failed: the finished `.part` file is then kept, and the error says to rename it yourself, because downloading again would replace it. An existing file at the output path is replaced only on success.
- If the server sends no length (for example with chunked encoding) and there is no expected hash or manifest, a clean end of the stream is the only sign that the file is whole. The download succeeds with `[WARN] Completeness not confirmed`, and `DownloadResult.completeness_confirmed` is `False`. Free disk space cannot be checked in advance either.
- A response with a `Content-Encoding` such as `gzip` is refused, because `identity` was requested and the saved bytes would not be the file's.

**Progress**: progress is written to standard error; results and log records keep going to standard output. On a terminal it is a live display (bar, speed, ETA, elapsed time, active workers, and a matrix of chunk states: done, active, waiting, failed or retrying). With many chunks, one cell stands for several, and the matrix never exceeds four rows. It covers the chunks planned so far, which with `--adaptive-chunks` is not yet the whole file. Log lines that would land on the terminal are printed above the display. When standard error is not a terminal, or `TERM` is `dumb` or `unknown`, a plain `progress:` line is written instead: at the start, about every 5 seconds while data arrives, and at the end. `NO_COLOR` removes the colours. When the server has not declared a size, only the bytes received, speed and elapsed time are shown. If no data arrives for 3 seconds, the live display shows `stalled`, a speed of zero and no ETA until it does.

**One session per output**: `download`, `resume` and `clean` hold a lock on `.ReliaDL/<name>.lock` beside the output for as long as they work on it. A second one for the same file, however its path is spelled, fails at once with exit status `1` and changes nothing. The lock file is removed when the session ends. One left by a killed process does not block the same user; their next session or `clean --yes` removes it. Another user is refused while that lock file is there, and cannot download anything into a directory whose `.ReliaDL` they may not open. Where the filesystem has no locks, or the directory cannot be written, sessions run unlocked and print a `session_lock` warning; do not start two for one output there. Sessions run by older releases hold no lock. On Windows the lock uses `msvcrt.locking`.

**Interrupting**: `Ctrl+C` (or `SIGTERM`) stops the transfer, saves the checkpoint, prints the `resume` command, and exits with status `130`. A single-stream download has no checkpoint and starts over next time; the message says whether its partial file was removed, or nothing was written and an earlier session's files were kept.

**Example**:
```bash
reliadl download \
  --url "https://cdn.example.com/datasets/models_v2.tar.gz" \
  --output "./downloads/models_v2.tar.gz" \
  --adaptive-chunks \
  --mirror "https://mirror.example.org/datasets/models_v2.tar.gz"
```

**Scheduling flags that cannot apply** are errors (exit status `1`, nothing is downloaded):

- `--adaptive-mirrors` or `--mirror` when no mirror differs from `--url`. Mirrors listed inside a manifest are not used.
- `--adaptive-chunks` or `--chunk-size` together with a manifest.

The same settings coming from a configuration file or the Python API may be shared defaults, so they only produce a warning, as do `download.mirrors` entries when adaptive mirror routing is off. Every session prints what it will actually do and logs it as the `download.policy` event (each warning as `scheduling.no_effect`):

```
[INFO] Scheduling: chunks=adaptive, mirrors=routed across 2 endpoints, sub-block repair=off
```

The former `--adachunk` and `--whittle` flags are rejected with the name of their replacement.

**Metrics**: `download` and `resume` take `--metrics-port PORT`, which serves Prometheus metrics on `http://127.0.0.1:PORT/metrics` until the command ends. `0` picks a free port and prints it. If the port cannot be bound, nothing is downloaded and the exit status is `1`. See [OBSERVABILITY.md](OBSERVABILITY.md) section 2.

**Tracing**: with the `otel` extra installed (`pip install 'reliadl[otel]'`), `download` and `resume` send OpenTelemetry spans to the collector named by `OTEL_EXPORTER_OTLP_ENDPOINT` or `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (OTLP/HTTP). An unreachable collector adds at most 2 seconds to the end of a download. See [OBSERVABILITY.md](OBSERVABILITY.md) section 3.

---

### 3.2 `resume` — Resume Interrupted Session

Resumes an interrupted transfer session using an atomic `.state` state file checkpoint.

**Syntax**:
```bash
reliadl resume --state-file STATE_FILE_PATH
```

**Parameters**:

| Parameter | Required | Description |
|---|---|---|
| `--state-file` | Yes | Absolute or relative path to `.state` checkpoint file |
| `--workers`, `--chunk-size`, `--limit-rate`, `--config` | No | As for `download`; the chunk layout recorded in the state file is kept, so `--chunk-size` only matters to the part an adaptive session had not planned yet (a warning says when it does nothing) |

Before continuing, the remote file is probed again: if its size or `ETag` has changed, the resume is refused. It is also refused, with the saved chunks kept, if the server no longer supports byte ranges; run `download` again to start over on a single connection. Every chunk the state file marks complete is re-hashed from `<output>.part`, and any that no longer match are downloaded again.

`resume` takes no scheduling flags. It restores what the state file records: adaptive chunk sizing, mirror routing with its mirror URLs, and the manifest path (for localized repair; if that file cannot be loaded, a warning says so and whole-chunk hashes are still checked). A configuration file can add a policy or replace the mirror list, but cannot switch a recorded one off; adaptive sizing has nothing to do once the state file plans every byte, and a warning says so. State files written by earlier releases record none of this and resume with the configured settings. A state file that does record it cannot be read by earlier releases; default sessions are unaffected.

**Example**:
```bash
reliadl resume --state-file "./downloads/.ReliaDL/models_v2.tar.gz.state"
```

---

### 3.3 `verify` — Cryptographic Whole-File Digest Check

Computes the SHA-256 hash digest of a target file and compares it against an expected hexadecimal digest in constant time.

**Syntax**:
```bash
reliadl verify --file FILE_PATH --expected-hash EXPECTED_HEX_DIGEST
```

**Parameters**:

| Parameter | Required | Description |
|---|---|---|
| `--file` | Yes | Target file path to verify |
| `--expected-hash` | Yes | Expected SHA-256 hex string (accepts `sha256:` prefix) |

**Example**:
```bash
reliadl verify \
  --file "./downloads/models_v2.tar.gz" \
  --expected-hash "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
```

---

### 3.4 `status` — Summarise Saved Sessions

A short, read-only summary of the saved session of one download, or of every session saved for files in a directory. Use `inspect-state` (4.4) for the full report on a particular state file.

**Syntax**:
```bash
reliadl status [PATH]
```

`PATH` is the output file of a download, or a directory (default: the current one). For a file it shows the status as last saved, the progress, when it was saved, the source URL (credentials redacted) and the `resume` command. For a directory it prints one line per session found in its `.ReliaDL` folder. A status of `DOWNLOADING` means the session was last saved while downloading; it does not say that a process is still running. If the state file is damaged, its backup is used and the output says so. If the file or directory to be read may not be looked at, that is an error with exit status `1`, not "no saved session". No file is modified.

Exit status is `1` when the named file has no saved session, or a session cannot be read.

---

### 3.5 `clean` — Remove an Abandoned Session

Deletes what a download that will not be resumed left behind.

**Syntax**:
```bash
reliadl clean OUTPUT_PATH [--yes]
```

Without `--yes` nothing is deleted: the files that would be removed are listed. With `--yes`, only these are removed:

- `<output>.part`
- `.ReliaDL/<name>.state` and `.ReliaDL/<name>.state.bak`, next to the output
- `.ReliaDL/<name>.lock`, if a session that did not finish left it
- the `.ReliaDL` folder, only if that leaves it empty

The finished output file is never removed. The names come from `OUTPUT_PATH`; the state file is read only to confirm that the session belongs to it. `clean` removes nothing and exits `1` when:

- a `.part` file exists but no state file ties it to the output (for example, one left by a killed single-stream download, or kept because its final rename failed). Delete it yourself if you know what it is
- the state is unreadable, or records another output or another partial file
- the output, the state folder or one of the files is a symlink, or one of the files is not a regular file
- a `download` or `resume` is running on it (see "One session per output" in 3.1). Do not rely on this where the filesystem has no locks or an older ReliaDL release is running
- a state file or its backup cannot be read

If a deletion fails, `clean` stops, says what was removed and what remains, and exits `1`; the state file is deleted last, so running it again can finish. Temporary files left by a crash during a save (`<name>.state.tmp.*`, `<name>.state.bak.tmp.*`) are not removed.

---

## 4. Enterprise Diagnostic & Benchmarking Commands

### 4.1 `doctor` — Host OS Environment & Storage Audit

Audits the host operating system, Python runtime, file descriptor limits, OpenSSL hardware acceleration, and positional write storage permissions.

**Syntax**:
```bash
reliadl doctor  # Run system environment diagnostic
```

**Diagnostic Checks**:
- Python Runtime Version (requires Python 3.10+)
- Cryptography OpenSSL Hardware Acceleration (`AVX2` / `SHA-NI`)
- Disk Positional Write & Storage Write Permissions
- File Descriptor / Handle Allocation Limits (`ulimit -n` / Win32 handles)

**Example Output**:
```text
======================================================================
 RELIADL SYSTEM ENVIRONMENT & STORAGE DIAGNOSTIC DOCTOR
======================================================================
[PASS] Python Runtime Compatible (3.13.14)
[PASS] OpenSSL / Cryptography Acceleration Active (v50.0.1)
[PASS] Positional IO & Storage Write Permissions Confirmed
[INFO] OS Platform: Windows (11)
[PASS] Windows Win32 Storage Handle Allocation Active
----------------------------------------------------------------------
 HEALTH CHECK PASSED: System environment is fully operational.
======================================================================
```

---

### 4.2 `benchmark` — High-Throughput Crypto & Network Audit

Measures raw multi-core SHA-256 digest throughput, segment Merkle tree generation rates, and latency percentiles (`p50`, `p90`, `p99`).

**Syntax**:
```bash
reliadl benchmark [--duration SECONDS] [--block-size KB] [--url TARGET_URL]
```

**Parameters**:

| Parameter | Default | Description |
|---|---|---|
| `--duration` | `6.0` | Test duration in seconds |
| `--block-size` | `64` | Cryptographic buffer block size in KB |
| `--url` | None | Optional HTTP endpoint to measure network round-trip time (RTT) |

**Example**:
```bash
reliadl benchmark --duration 10 --block-size 64
```

---

### 4.3 `probe` — Infrastructure Pre-Flight Diagnostic

Tests target endpoints for HTTP range request support (`Accept-Ranges`), HTTP/2 multiplexing, Content-Length header declaration, and corporate proxy tunnel authentication.

**Syntax**:
```bash
reliadl probe --url TARGET_URL [--proxy PROXY_URL] [--timeout SECONDS]
```

**Parameters**:

| Parameter | Default | Description |
|---|---|---|
| `--url` | Required | Target endpoint URL to probe |
| `--proxy` | None | Optional SOCKS5 or HTTP CONNECT proxy URL |
| `--timeout` | `10.0` | Connection probe timeout in seconds |

**Example**:
```bash
reliadl probe \
  --url "https://storage.corp.internal/artifacts/model.bin" \
  --proxy "socks5h://service_account:secret@proxy.corp.internal:1080"
```

---

### 4.4 `inspect-state` — Checkpoint & Manifest Diagnostic

Reads persisted `.state` checkpoint files (JSON) or `.cgmanifest` catalogs without downloading
anything or modifying any file. Files ending in `.state` or `.state.bak` are always read as state;
otherwise a `.cgmanifest` extension, or `manifest` in the file name, selects the manifest reader.

If a state file is missing or corrupt and `<file>.bak` is readable, the report is built from the
backup and says so. The damaged primary is left as it is.

**Syntax**:
```bash
reliadl inspect-state --state-file FILE_PATH [--json]
```

**Parameters**:

| Parameter | Default | Description |
|---|---|---|
| `--state-file` | Required | Path to `.state` checkpoint file or `.cgmanifest` manifest catalog |
| `--json` | `false` | Output diagnostic findings as formatted JSON |

**Example**:
```bash
reliadl inspect-state --state-file "./downloads/.reliadl/model.bin.state" --json
```

**State report fields** (`--json`):

| Field | Meaning |
|---|---|
| `state_file`, `version`, `download_id` | Inspected path, state format version, session identifier |
| `url`, `target_path`, `output_path`, `status` | Source, destination and lifecycle status |
| `file_size`, `bytes_total` | Artifact size; total from persisted statistics, else `file_size` |
| `bytes_downloaded` | Sum of the sizes of completed chunks |
| `total_chunks`, `completed_chunks`, `pending_chunks`, `failed_chunks`, `abandoned_chunks` | Chunk counts |
| `retry_count`, `failures` | Retries summed over chunks; `chunk_index` and `message` per chunk with an error |
| `created_at`, `updated_at` | Timestamps |
| `recovered_from_backup` | `true` if the report came from the `.bak` file |

With `--json`, standard output carries only the report; errors and log records go to standard
error. A missing, corrupt or incompatible file exits with status `1`.

---

### 4.5 `top` — Real-Time Telemetry Dashboard

Prints the metrics served by a local Prometheus exporter, such as a download started with `--metrics-port` (pass `top` the same port), every 2 seconds until interrupted. If the server does not answer, or answers with an error, it says so and prints no figures.

**Syntax**:
```bash
reliadl top [--metrics-port PORT] [--once]
```

**Parameters**:

| Parameter | Default | Description |
|---|---|---|
| `--metrics-port` | `9090` | Target Prometheus metrics HTTP port |
| `--once` | `false` | Output single metrics snapshot and exit; exit status `1` if there was none |

**Example**:
```bash
reliadl top --metrics-port 9090 --once
```

---

### 4.6 `hash-tree` — Segment Merkle Tree Cryptographic Audit

Computes segment leaf hashes, constructs a domain-separated binary Merkle tree, and verifies file integrity against an expected Merkle tree root.

**Syntax**:
```bash
reliadl hash-tree --file FILE_PATH [--merkle-root HEX_ROOT] [--block-size BYTES]
```

**Parameters**:

| Parameter | Default | Description |
|---|---|---|
| `--file` | Required | Target file path to audit |
| `--merkle-root` | None | Expected 64-character Merkle tree root hex digest |
| `--block-size` | `4096` | Segment block size in bytes (default 4 KB) |

**Example**:
```bash
reliadl hash-tree \
  --file "./downloads/models_v2.tar.gz" \
  --merkle-root "0c87a05c634ecf1ef2a43d5b1f30e650022efd9910aac1768faf69e1f1b92396" \
  --block-size 4096
```

---

## 5. Exit Codes Reference

ReliaDL CLI returns standardized exit codes for automation scripts and CI/CD pipelines:

| Exit Code | Classification | Meaning |
|---|---|---|
| `0` | `SUCCESS` | Command executed successfully; validation passed |
| `1` | `ERROR` | General failure, invalid configuration, or verification failure |

---

## 6. Troubleshooting & Common Errors

### Command Not Found (`reliadl: command not found`)
- **Cause**: Python `Scripts/` directory is not included in system `PATH`.
- **Solution**: Execute using `python -m reliadl.cli <subcommand>` or append your Python Scripts directory (`site-packages/../Scripts`) to your operating system PATH environment variable.

### Range Header Warning (`Accept-Ranges: None`)
- **Cause**: Target HTTP server does not support parallel range requests.
- **Solution**: None needed; `download` falls back to a single connection automatically. That download cannot be resumed (see section 3.1).

### State File Not Found (`State file not found`)
- **Cause**: Resume command provided invalid state file path.
- **Solution**: Inspect the default hidden state directory (`./downloads/.reliadl/`) using `reliadl inspect-state`.
