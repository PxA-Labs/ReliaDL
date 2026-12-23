# Deployment & Operations Guide — ReliaDL

> **Audience**: DevOps Engineers, System Administrators
> **Reading time**: ~10 minutes

---

## 1. System Requirements

### 1.1 Minimum Requirements

| Resource | Minimum | Recommended |
|---|---|---|
| **Python** | 3.10+ | 3.12+ (best asyncio performance) |
| **RAM** | 128 MB free | 512 MB free |
| **Disk Space** | 2× target file size | 2.5× target file size (chunks + output + buffer) |
| **Network** | Any internet connection | 10+ Mbps recommended |
| **OS** | Linux, macOS, Windows 10+ | Linux (best async I/O performance) |
| **CPU** | 1 core | 2+ cores (hash computation + I/O) |

### 1.2 Disk Space Calculation

```
Required disk space = file_size              (final output)
                    + file_size              (chunk files during download)
                    + ~10 MB                 (state files, logs)
                    + buffer                 (10% safety margin)

Example for a 100 GB file:
  Required = 100 GB + 100 GB + 10 MB + 20 GB = ~220 GB
  
After assembly and cleanup:
  Final usage = 100 GB (output file only)
```

---

## 2. Installation

### 2.1 From PyPI (Recommended)

```bash
pip install ReliaDL
```

### 2.2 From Source

```bash
git clone https://github.com/PxA-Labs/ChunkGuard.git
cd ChunkGuard
pip install -e ".[dev]"
```

### 2.3 Docker

Official multi-architecture images are published to GitHub Container Registry for every tagged release. See [DOCKER.md](DOCKER.md) for the full container deployment guide.

```bash
# Pull the official image (linux/amd64 or linux/arm64 — auto-selected)
docker pull ghcr.io/pxa-labs/reliadl:latest

# Run a download
docker run --rm \
  -v "$(pwd)/downloads:/downloads" \
  ghcr.io/pxa-labs/reliadl:latest \
  download --url "https://example.com/file.iso" --output /downloads/file.iso
```

### 2.4 Dependencies

```
pydantic>=2.13.5          # Configuration validation
PyYAML>=6.0.3             # YAML config parser
structlog>=26.1.0         # Structured logging
jsonschema>=4.26.0        # Manifest schema validation
cryptography>=50.0.1      # Ed25519 manifest signatures
httpx>=0.28.1             # HTTP client
rich>=15.0.0              # Download progress display

# Optional extras
httpx[http2]              # `pip install reliadl[http2]`, for HTTP/2
httpx[socks]              # `pip install reliadl[socks]`, for SOCKS5 proxies

# The CLI uses stdlib argparse and disk I/O is offloaded with asyncio.to_thread;
# click and aiofiles are not used.
# This list mirrors requirements.txt -- change both together.
```

---

## 3. Configuration

### 3.1 Configuration File Locations

Checked in order (first found wins):

1. `--config` CLI flag
2. `RELIADL_CONFIG` environment variable
3. `./ReliaDL.yaml` (current directory)
4. `~/.config/ReliaDL/config.yaml` (user config)
5. Built-in defaults

### 3.2 Production Configuration Example

```yaml
# /etc/ReliaDL/config.yaml — Production Configuration

download:
  chunk_size: "16MB"                    # Larger chunks for stable networks
  max_parallel_workers: 8               # Saturate available bandwidth
  verify_on_complete: true
  cleanup_chunks_on_complete: true
  pre_check_disk_space: true

network:
  connect_timeout: 15                   # Faster failure detection
  read_timeout: 120                     # Shorter timeout for responsive servers
  max_redirects: 3
  user_agent: "ReliaDL/1.0 (Production)"
  http2: true
  verify_ssl: true
  max_bandwidth: 0                      # No limit in production

retry:
  max_attempts: 5                       # More retries for reliability
  base_delay: 2.0
  max_delay: 120.0                      # Longer max delay for rate limiting
  backoff_factor: 2.0
  jitter_factor: 0.5

logging:
  level: "INFO"
  format: "json"
  file: "/var/log/ReliaDL/download.log"

progress:
  update_interval: 1.0
  show_speed: true
  show_eta: true
  show_chunk_details: false
```

### 3.3 Environment Variable Reference

Two forms are read, and the prefix is case-sensitive: `RELIADL_`, not
`ReliaDL_`. `CHUNKGUARD_` is accepted as a legacy alias for both forms.

**Named shortcuts** — a fixed list, each mapped to one setting:

```bash
export RELIADL_CHUNK_SIZE="16MB"
export RELIADL_WORKERS=8
export RELIADL_RETRIES=5
export RELIADL_VERIFY_SSL=true
export RELIADL_HTTP2=true
export RELIADL_USER_AGENT="ReliaDL/1.0"
export RELIADL_LOG_LEVEL=INFO
export RELIADL_LOG_FORMAT=json
```

**Generic `SECTION__KEY` form** — reaches any key in the YAML, using a double
underscore to separate section from key. Use this for anything without a
shortcut:

```bash
export RELIADL_NETWORK__CONNECT_TIMEOUT=15
export RELIADL_NETWORK__READ_TIMEOUT=120
export RELIADL_NETWORK__MAX_REDIRECTS=10
export RELIADL_LOGGING__FILE=/var/log/reliadl/download.log
export RELIADL_DOWNLOAD__MANIFEST_PATH=/etc/reliadl/artifact.cgmanifest
```

There is no `RELIADL_CONNECT_TIMEOUT`, `RELIADL_READ_TIMEOUT` or
`RELIADL_LOG_FILE` shortcut; earlier revisions of this guide listed all three,
and because an unrecognized variable is ignored rather than rejected, setting
them changed nothing and reported nothing.

---

## 4. Monitoring

### 4.1 Log-Based Monitoring

ReliaDL emits structured JSON logs that integrate with any log aggregation system:

**Key Log Events to Monitor**:

| Event | Level | Meaning | Action |
|---|---|---|---|
| `download_started` | INFO | New download initiated | Track |
| `download_completed` | INFO | Download finished successfully | Track completion rate |
| `download_failed` | ERROR | Download failed permanently | Alert |
| `chunk_download_complete` | DEBUG | Individual chunk done | Track throughput |
| `chunk_download_failed_retrying` | WARNING | Chunk failed, will retry | Monitor retry rate |
| `chunk_abandoned` | ERROR | Chunk exceeded max retries | Alert |
| `hash_mismatch_chunk` | WARNING | Chunk integrity failure | Monitor integrity rate |
| `hash_mismatch_file` | CRITICAL | Whole file integrity failure | Immediate alert |
| `disk_space_low` | WARNING | Available space below threshold | Alert |
| `state_file_write_failed` | ERROR | Could not persist state | Alert |
| `server_etag_changed` | WARNING | File changed on server | Investigate |

### 4.2 Metrics for Dashboards

[OBSERVABILITY.md](OBSERVABILITY.md) section 2.1 is the single source of truth
for metric names and carries the current wiring status. In summary: six metrics
are registered, all under the legacy `chunkguard_` namespace, all unlabelled,
and the engine does not yet increment any of them — a scrape returns zeros.

| Metric | Type |
|---|---|
| `chunkguard_bytes_downloaded_total` | Counter |
| `chunkguard_chunk_retries_total` | Counter |
| `chunkguard_chunk_download_duration_seconds` | Histogram |
| `chunkguard_chunk_throughput_bytes_per_second` | Histogram |
| `chunkguard_active_workers` | Gauge |
| `chunkguard_download_progress_ratio` | Gauge |

An earlier revision of this guide listed twelve `ReliaDL_*` metrics, including
`ReliaDL_hash_mismatches_total`. None of those names exist.

### 4.3 Example Grafana Dashboard Panels

```
┌─────────────────────────────────────────────────────────────┐
│  Download Success Rate (24h)    │  Active Downloads          │
│  ████████████████████ 99.7%     │  ▓▓▓░░░░░  3/8             │
├─────────────────────────────────┤─────────────────────────────│
│  Throughput (MB/s)              │  Chunk Retry Rate           │
│  ▁▂▃▅▇█▇▅▃▂▁ (peak: 450 MB/s) │  ▁▁▁▂▁▁▁▁ 0.3%            │
├─────────────────────────────────┤─────────────────────────────│
│  Hash Mismatches (7d)           │  Disk Space Remaining       │
│  ●●○○○○○ 2 total               │  ████████████░░░ 78%        │
└─────────────────────────────────┴─────────────────────────────┘
```

---

## 5. Operational Procedures

### 5.1 Starting a Download

```bash
# Basic
ReliaDL download \
  "https://releases.example.com/app-v2.0.iso" \
  "/data/downloads/app-v2.0.iso"

# Production (with hash, more workers, custom config)
ReliaDL download \
  --hash "sha256:e3b0c44298fc1c149afbf4c8996fb924..." \
  --workers 8 \
  --chunk-size 16MB \
  --config /etc/ReliaDL/config.yaml \
  "https://releases.example.com/app-v2.0.iso" \
  "/data/downloads/app-v2.0.iso"
```

### 5.2 Monitoring a Running Download

```bash
# Check status from state file
ReliaDL status /data/downloads/.ReliaDL/app-v2.0.iso.state

# JSON output for scripting
ReliaDL status --json /data/downloads/.ReliaDL/app-v2.0.iso.state
```

### 5.3 Resuming After Failure

```bash
# Resume with same settings
ReliaDL resume /data/downloads/.ReliaDL/app-v2.0.iso.state

# Resume with more workers
ReliaDL resume --workers 16 /data/downloads/.ReliaDL/app-v2.0.iso.state
```

### 5.4 Post-Download Verification

```bash
ReliaDL verify \
  /data/downloads/app-v2.0.iso \
  "e3b0c44298fc1c149afbf4c8996fb924..."
```

### 5.5 Cleanup

```bash
# Remove state and chunk files for a completed download
rm -rf /data/downloads/.ReliaDL/app-v2.0.iso.*

# Cleanup all completed state files (keeps failed for inspection)
find /data/downloads/.ReliaDL/ -name "*.state" -exec \
  sh -c 'grep -q "COMPLETE" "$1" && rm -rf "${1%.state}"*' _ {} \;
```

---

## 6. Troubleshooting

### 6.1 Common Issues

| Symptom | Likely Cause | Solution |
|---|---|---|
| Download immediately fails | Server returns 403/404 | Check URL, authentication, server access |
| Very slow download | Single worker, small chunk size | Increase `--workers` and `--chunk-size` |
| Many chunk retries | Unreliable network or server throttling | Increase `--retries`, check network stability |
| "Disk full" error | Insufficient space | Need 2× file size during download; free space |
| Resume fails with "file changed" | Server file updated since last attempt | Delete state and restart |
| Hash mismatch on every retry | Server serving different content | Verify URL correctness, check CDN cache consistency |
| State file parse error | Corrupted state file | Delete `.state` file, restart download |
| SSL certificate error | Expired or untrusted certificate | Update CA certificates, or `--no-verify-ssl` (NOT recommended) |

### 6.2 Debug Mode

```bash
# Enable verbose debug logging
ReliaDL download --verbose \
  "https://example.com/file.iso" \
  "/data/file.iso" 2>&1 | tee /var/log/ReliaDL/debug.log
```

### 6.3 Network Diagnostics

```bash
# Test if server supports Range requests
curl -I -H "Range: bytes=0-0" https://example.com/file.iso

# Expected: HTTP 206 Partial Content
# If HTTP 200: Server doesn't support Range requests

# Test connectivity
curl -v --head https://example.com/file.iso
```

---

## 7. Automation & CI/CD Integration

### 7.1 Shell Script Example

```bash
#!/bin/bash
set -euo pipefail

URL="https://artifacts.example.com/build-${BUILD_ID}/artifact.tar.gz"
OUTPUT="/artifacts/artifact.tar.gz"
EXPECTED_HASH="${ARTIFACT_SHA256}"

echo "Downloading artifact for build ${BUILD_ID}..."

ReliaDL download \
  --hash "sha256:${EXPECTED_HASH}" \
  --workers 4 \
  --retries 5 \
  "${URL}" "${OUTPUT}"

echo "[SUCCESS] Download complete and verified"
```

### 7.2 GitHub Actions Example

```yaml
- name: Download large artifact
  run: |
    pip install ReliaDL
    ReliaDL download \
      --hash "sha256:${{ env.ARTIFACT_HASH }}" \
      --workers 4 \
      "${{ env.ARTIFACT_URL }}" \
      "./artifacts/model.bin"
```

### 7.3 Docker Compose Service

```yaml
services:
  downloader:
    image: ReliaDL:latest
    volumes:
      - ./downloads:/downloads
      - ./config:/config:ro
    command: >
      download
        --config /config/ReliaDL.yaml
        --hash "sha256:${FILE_HASH}"
        "${FILE_URL}"
        "/downloads/${FILE_NAME}"
    restart: "no"
```

### 7.4 Systemd Service Template

```ini
# /etc/systemd/system/chunkguard-batch.service
[Unit]
Description=ChunkGuard Automated Artifact Download Service
After=network.target

[Service]
Type=oneshot
User=chunkguard
Group=chunkguard
ExecStart=/usr/local/bin/chunkguard download \
  --config /etc/chunkguard/config.yaml \
  --url "https://releases.example.com/dataset.parquet" \
  --output "/data/datasets/dataset.parquet"
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

### 7.5 Kubernetes Batch Job

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: chunkguard-artifact-sync
spec:
  template:
    spec:
      containers:
        - name: chunkguard
          image: ghcr.io/pxa-labs/chunkguard:1.0.0
          args:
            - "download"
            - "--config"
            - "/etc/chunkguard/chunkguard.yaml"
            - "--url"
            - "https://models.internal/weights.safetensors"
            - "--output"
            - "/models/weights.safetensors"
          volumeMounts:
            - name: model-storage
              mountPath: /models
            - name: config-volume
              mountPath: /etc/chunkguard
      restartPolicy: OnFailure
      volumes:
        - name: model-storage
          persistentVolumeClaim:
            claimName: model-pvc
        - name: config-volume
          configMap:
            name: chunkguard-config
```
