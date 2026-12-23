# observability and monitoring, Metrics & Monitoring — ChunkGuard

> **Audience**: SREs, DevOps, Platform Engineers, System Operators
> **Status**: Production Standard
> **Reading time**: ~15 minutes

---

## 1. Overview

ChunkGuard is designed with cloud-native, enterprise-grade observability and monitoring across three telemetry pillars:
1. **Metrics**: Real-time Prometheus metrics for scrapers and Prometheus Pushgateway.
2. **Distributed Tracing**: OpenTelemetry (OTel) instrumentation for end-to-end distributed tracing across microservices.
3. **Structured Logging**: JSON-formatted log streams compatible with Datadog, Elasticsearch/Logstash/Kibana (ELK), Splunk, and AWS CloudWatch.

```
                     ┌───────────────────────────────┐
                     │     ChunkGuard Telemetry      │
                     └───────────────┬───────────────┘
                                     │
         ┌───────────────────────────┼───────────────────────────┐
         │                           │                           │
         ▼                           ▼                           ▼
┌───────────────────┐       ┌───────────────────┐       ┌───────────────────┐
│ Prometheus Metrics│       │  OpenTelemetry    │       │ Structured JSON   │
│   (HTTP scrape)   │       │  (OTLP Exporter)  │       │ Logs (structlog)  │
└────────┬──────────┘       └────────┬──────────┘       └────────┬──────────┘
         │                           │                           │
         ▼                           ▼                           ▼
[ Grafana / PromQL ]        [ Jaeger / Datadog ]        [ ELK / CloudWatch ]
```

---

## 2. Prometheus Metrics Specification

### 2.1 Metrics Catalog

The download engine feeds these when it is given a `DownloadMetrics`, which the
`--metrics-port` option of `download` and `resume` does for you.

These are the metrics `DownloadMetrics` actually registers. The list is
deliberately short, and it is the complete set — a dashboard or alert rule built
on any other name will never fire, because nothing emits it.

| Metric Name | Type | Labels | Description |
|---|---|---|---|
| `chunkguard_bytes_downloaded_total` | Counter | none | Total bytes successfully downloaded |
| `chunkguard_chunk_retries_total` | Counter | none | Total chunk download attempts that were retried |
| `chunkguard_chunk_download_duration_seconds` | Histogram | none | Wall-clock duration of individual chunk downloads |
| `chunkguard_chunk_throughput_bytes_per_second` | Histogram | none | Observed throughput of individual chunk downloads |
| `chunkguard_active_workers` | Gauge | none | Workers currently transferring a chunk |
| `chunkguard_download_progress_ratio` | Gauge | none | Fraction of the transfer completed, from 0 to 1 |

**On the `chunkguard_` prefix.** It is the default `namespace` argument of
`DownloadMetrics` and predates the rename to ReliaDL. It is kept because changing
it silently breaks every existing dashboard and recording rule. Pass
`DownloadMetrics(registry, namespace="reliadl")` to change it.

**No labels.** Every metric above is unlabelled. Earlier revisions of this
document described labels such as `status`, `download_id` and `mount_point`;
none are implemented, so no metric can be split by them.

**When they change.** Bytes, duration, throughput and progress move when a chunk
completes, not as its bytes arrive. A single-stream download (no byte ranges)
counts as one chunk, though its progress ratio moves as data arrives; while the
server has sent no length, the ratio stays 0 until the end. `bytes_downloaded`
counts this process's transfer only: chunks a resume finds on disk are not
counted, though they are in the progress ratio. The two histograms have no series
until a chunk completes.

### 2.2 Serving them

```bash
reliadl download --url https://example.com/file.iso --output file.iso --metrics-port 9100
curl http://127.0.0.1:9100/metrics
reliadl top --metrics-port 9100 --once
```

The server listens on `127.0.0.1` only and closes when the command ends, so a
scraper sees a download only while it runs, and may miss its last values. Port `0`
picks a free port, which is printed. If the port cannot be bound the command
stops before downloading anything.

From Python, pass the metrics to the engine and serve them yourself:

```python
from reliadl.download_engine import DownloadEngine
from reliadl.telemetry import DownloadMetrics, MetricsServer

metrics = DownloadMetrics()
with MetricsServer(metrics.registry, port=9100):
    await DownloadEngine(metrics=metrics).download(url, "file.iso")
```

A scraper whose `Accept` header asks for `application/openmetrics-text` gets
OpenMetrics 1.0.0; any other gets the Prometheus text format (0.0.4). If a metric
cannot be recorded, one `metrics.error` warning is logged and the download carries
on. There is no Pushgateway support, and the `telemetry.metrics` keys in the
configuration file are not read.

---

## 3. OpenTelemetry (OTel) Distributed Tracing

### 3.1 Turning it on

Install the extra and name an OTLP collector in the standard environment variable:

```bash
pip install 'reliadl[otel]'
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 \
    reliadl download --url https://example.com/file.iso --output file.iso
```

`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (a full URL, ending in `/v1/traces`) works
too. Spans are sent over OTLP/HTTP (protobuf), normally port 4318; gRPC is not
supported. The other standard `OTEL_*` variables that the OpenTelemetry SDK and
this exporter read (headers, timeout, sampler, `OTEL_SERVICE_NAME`, which
defaults to `reliadl`) apply as usual. The `telemetry.tracing` keys in the
configuration file are not read.

A library caller can instead pass `tracer_provider=` or `tracer=` to
`DownloadEngine`, and then owns flushing and shutting it down. ReliaDL never
installs a global tracer provider. If the application has an active span,
`download.session` becomes its child.

Without an endpoint or a passed tracer, OpenTelemetry is not imported and nothing
is traced. With an endpoint but without the extra, one warning is logged and the
download carries on.

### 3.2 Collector problems

Spans are exported in the background. At the end of each download ReliaDL waits
at most **2 seconds** for the rest to be sent, so an unreachable or slow
collector adds up to 2 seconds per download, logs `tracing.flush_timeout`, and
spans not sent by then may be lost. The exporter's own error messages are limited
to one a minute. A very large download can also outrun the SDK's span queue
(`OTEL_BSP_MAX_QUEUE_SIZE`), which drops spans.

### 3.3 Span hierarchy

```
download.session                 one download() or resume() call
  └── download.worker            one per parallel worker
        └── download.chunk       one per attempt at a chunk
              └── storage.write  one per buffered write to the .part file
```

A retried chunk has one `download.chunk` span per attempt. A single-stream
download (server without byte ranges) has one worker, and one chunk span per
attempt covering the whole file. The probe request has no span of its own.
`storage.write` includes the wait for a free thread.

### 3.4 Attributes and status

| Span | Attributes |
|---|---|
| `download.session` | `server.address`, `reliadl.download.id`, `reliadl.download.mode` (`parallel` or `single-stream`), `reliadl.download.resumed`, `reliadl.file.size`, `reliadl.file.hash_verification` |
| `download.worker` | `reliadl.worker.index` |
| `download.chunk` | `reliadl.chunk.index`, `reliadl.chunk.byte_range` (`first-last`), `reliadl.chunk.attempt`, `server.address` (the host asked, which changes with the mirror), `http.response.status_code`, `reliadl.chunk.hash_verification` |
| `storage.write` | `reliadl.write.offset`, `reliadl.write.bytes` |

`hash_verification` is `passed`, `failed` or `not_checked`. A chunk is checked
only when a manifest gives its digest; a single stream is checked as a whole file,
on the session span. A span ends with status OK, or ERROR with the exception type
as description and `error.type`. A cancelled span is ERROR with description
`cancelled` and `reliadl.cancelled=true`.

Spans carry host names only: never a URL, its path, query, fragment or
credentials, and never an error message, which could quote them.

---

## 4. Structured Logging Specification

Logs are output as single-line JSON objects conforming to the schema:

```json
{
  "timestamp": "2026-08-24T08:00:15.123456Z",
  "level": "INFO",
  "logger": "chunkguard.download_engine",
  "event": "chunk_download_complete",
  "download_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "chunk_index": 12,
  "size_bytes": 8388608,
  "duration_ms": 245.8,
  "throughput_mbps": 272.9,
  "sha256": "5e884898da28047151d0e56f8dc6292773603d0d6aabbdd62a11ef721d1542d8",
  "verified": true,
  "worker_id": 3
}
```

---

## 5. Prometheus Alerting Rules

```yaml
# chunkguard-alerts.rules.yaml
groups:
  - name: chunkguard_alerts
    rules:
      - alert: ReliaDLHighRetryRate
        expr: rate(chunkguard_chunk_retries_total[5m]) > 0.5
        for: 2m
        labels:
          severity: warning
        annotations:
          summary: "ReliaDL chunk retry rate is elevated"
          description: "Sustained chunk retries indicate network drops, 5xx responses, or digest mismatches."

      - alert: ReliaDLDownloadStalled
        expr: chunkguard_active_workers > 0 and rate(chunkguard_bytes_downloaded_total[5m]) == 0
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "ReliaDL download stalled"
          description: "Active workers present but no bytes transferred for more than 5 minutes."

      - alert: ReliaDLSlowChunks
        expr: histogram_quantile(0.95, rate(chunkguard_chunk_download_duration_seconds_bucket[10m])) > 60
        for: 10m
        labels:
          severity: warning
        annotations:
          summary: "ReliaDL p95 chunk duration above 60s"
          description: "Chunks are completing slowly; check mirror health and bandwidth limits."
```

`ReliaDLDownloadStalled` also fires for a healthy transfer whose single chunk, or
single stream, takes longer than the window, because bytes are counted when it
completes.

**There is no integrity alert**, because no metric counts digest mismatches.
`chunk_retries_total` rises when a chunk fails verification, but it rises for
network failures too and cannot distinguish them. An integrity counter is the
single most valuable addition to this catalog, given that integrity is what the
system is for; it does not exist yet, and an alert written against a name from
an earlier revision of this document would never fire.

---

## 6. SRE Operational Runbook

Metrics exist only while a download started with `--metrics-port` (or a caller's
own server) is running, so these steps rely on logs and the CLI.

### 6.1 Diagnosing Stalled Downloads
1. Inspect the log stream for `event="worker_timeout"` or HTTP 429 rate-limiting.
2. Verify whether the server still advertises `Accept-Ranges`, or whether
   `Retry-After` is active.
3. Run `reliadl inspect-state <state-file>` to see which chunks are outstanding
   and how far each got.
4. Run `reliadl probe --url <url>` to re-check range support and reachability.

### 6.2 Responding to Hash Corruption
1. Run `reliadl manifest verify --manifest <manifest> --file <path>` to establish
   whether the artifact or the manifest is at fault, and whether the Merkle root
   and signature still hold.
2. With a manifest present the engine reports the failing chunk and sub-block
   index in its logs; without one, a whole-file mismatch is attributable to
   nothing more specific than the transfer.
3. If failures persist across retries from one source, re-run with
   `--mirror <alternate-url>` so routing can demote the offending mirror.
4. Run `reliadl verify --file <path> --expected-hash <hash>` on a separate host
   to rule out local disk corruption.
