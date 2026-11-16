# Assignment 3 — What the Project Is, All Changes, New Additions & Workflows

> Companion guide to [`README.md`](../README.md) (modeled on [`ESD-2/docs/A2_CHANGES.md`](../../ESD-2/docs/A2_CHANGES.md)). Explains what this project is, every file added or changed in Assignment 3, and how requests, data, metrics, logs, fault injection, and load balancing move end to end.

---

## 1. What This Project Is (A1 → A2 → A3 Evolution)

This repository implements a **multi-replica Attendance Tracking System** extended across three Enterprise Software Development assignments:

1. **Assignment 1 (Observability):** Built a single-process Flask attendance app (`:5000`) with Prometheus metrics (`http_requests_total`, `http_request_duration_seconds`, `in_flight_requests`, business counters/histograms/summaries), Grafana dashboards, and structured JSON logging via Filebeat → Elasticsearch → Kibana.
2. **Assignment 2 (HTTP APIs, gRPC & Metrics):** Refactored business rules out of Flask into `attendance_core/`, replaced A1's in-memory dicts with a shared **SQLite WAL database**, hardened the HTTP REST API (`/api/v1/...`, OpenAPI, `Idempotency-Key`, sliding-window rate limiting, RFC 9457 errors, resilient caller), and added a separate **unary gRPC service** (`:50051` + `:9102` metrics) sharing the same database and W3C `trace_id` correlation.
3. **Assignment 3 (Load Balancing & Observability with Envoy):** Scales the HTTP + gRPC application to **three identical container replicas** (`replica-a`, `replica-b`, `replica-c` on a static Docker subnet `10.250.0.0/24`), places **Envoy Proxy v1.30** in front of both HTTP (`:8080`) and gRPC (`:9090`), and evaluates **five Envoy routing policies** under a strict open-loop fixed-rate workload (`scripts/load_generator.py`) while observing per-replica behavior through Prometheus, Grafana, Filebeat, Elasticsearch, and Kibana.

---

## 2. Complete File Map (All New & Changed Files in Assignment 3)

| File / Folder | Status | What It Does & What Changed from A2 |
| --- | --- | --- |
| `Dockerfile`, `start.sh`, `requirements.txt` | **New (A3)** | Single container image (`python:3.12-slim`) running both Gunicorn HTTP (`:8000`, 1 worker / `HTTP_THREADS=64`) and gRPC (`:50051` + Prometheus `:8001`). `start.sh` uses `wait -n` so if either process dies or the container stops, both HTTP and gRPC go down together. |
| `docker-compose.yml` | **Rewritten (A3)** | Defines the 9-container stack on static IPv4 subnet `a3net` (`10.250.0.0/24`): `replica-a` (`.11`), `replica-b` (`.12`), `replica-c` (`.13`), `envoy` (`.20`), `prometheus` (`.30:9091`), `grafana` (`.40:3000`), `elasticsearch` (`.50:9200`), `kibana` (`.55:5601`), and `filebeat` (`.60`). |
| `app/obs.py` | **New (A3)** | Shared observability module for HTTP and gRPC: reads `REPLICA_ID` (`A`/`B`/`C`), attaches static `replica` label to all Prometheus metrics, primes zero-valued series (`prime_metrics()`) so idle replicas render at `0`, writes NDJSON logs to stdout + `/logs/replica-<ID>-<svc>.log`, and polls `/data/control/delay_<ID>.ms` every `0.5s` for runtime fault injection. |
| `app/db.py` | **New (A3)** | Shared SQLite database at `/data/attendance.db` (`WAL` mode, `busy_timeout=5000`, `synchronous=NORMAL`), pre-seeded with 100 students (`S001`–`S100`) × 10 dates and enforced by `UNIQUE(student_id, class_date)` so duplicate writes are prevented across all replicas. |
| `app/http_app.py` | **New (A3)** | Flask HTTP API (`GET /api/attendance/<student_id>`, `POST /api/attendance`, `/health`, `/metrics`) under single-worker multi-threaded Gunicorn (exact in-process `http_active_requests` gauge). Sets `X-Served-By: <REPLICA_ID>` and `X-Trace-Id` response headers; skips instrumentation on `/health` and `/metrics`. |
| `app/attendance.proto`, `app/attendance_pb2*.py`, `app/grpc_server.py` | **New (A3)** | Unary gRPC `AttendanceService` (`GetAttendance`, `MarkAttendance`), `grpc.health.v1.Health` (for Envoy active gRPC health checks), and `ObservabilityInterceptor` (tracks `grpc_active_requests`, `grpc_requests_total`, `grpc_request_duration_seconds`, sends `x-served-by` initial metadata, propagates `x-trace-id`, exposes `:8001/metrics`). |
| `envoy/generate_configs.py` | **New (A3)** | Renders all 5 Envoy policies from one template so listener, access-log, HTTP/2, and circuit-breaker (`100,000`) settings cannot drift. Uses `type: STATIC` endpoints (`10.250.0.11`–`.13`) so Envoy never bypasses active health checks via Docker DNS removal. |
| `envoy/envoy-part-a-single.yaml`, `envoy-part-c-rr.yaml`, `envoy-part-d-weighted.yaml`, `envoy-part-d-least-request.yaml`, `envoy-part-d-healthcheck.yaml`, `active.yaml` | **New (A3)** | Swap-ready Envoy v1.30 configurations for Part A/B (A-only), Part C / D.2a (`ROUND_ROBIN 1:1:1`), Part D.1 (`ROUND_ROBIN 2:1:1`), Part D.2b (`LEAST_REQUEST` P2C `choice_count: 2`), and Part D.3 (`ROUND_ROBIN` + active HTTP/gRPC health checks). `active.yaml` is mounted into Envoy at `/etc/envoy/envoy.yaml`. |
| `observability/prometheus.yml` | **New (A3)** | Scrapes `10.250.0.11–.13:8000` (`attendance-http`), `10.250.0.11–.13:8001` (`attendance-grpc`), and `10.250.0.20:9901` (`envoy`) directly every `2s`. Uses `metric_relabel_configs` (`keep` `http_.*` on `:8000`, `grpc_.*` on `:8001`) so primed zero-series in one process never collide with the other. |
| `observability/filebeat.yml` | **New (A3)** | Uses `filestream` + `ndjson` parser on `/logs/envoy.log` and `/logs/replica-*.log`, normalizes Envoy's string `"duration_ms"` (`float`) and `"response_code"` (`integer`) via `convert` processors, and ships to `10.250.0.50:9200` (`attendance-logs-%{+yyyy.MM.dd}`). |
| `observability/elasticsearch/ilm-policy.json`, `index-template.json`, `setup-ilm.sh` | **New / Adapted (A3)** | 3-day log retention ILM policy (`attendance-logs-policy`), explicit mappings for all Envoy + replica JSON fields (`trace_id` as `keyword`, `duration_ms` as `float`, etc.), and one-time script to apply ILM/template and register the `attendance-logs-*` Kibana Data View. |
| `observability/grafana/provisioning/*` & `dashboards/a3-load-balancing.json` | **New (A3)** | Provisions Prometheus (`uid: prometheus`) and Elasticsearch (`uid: elasticsearch`) datasources and a 15-panel dashboard (`uid: a3-envoy-lb`) showing per-replica HTTP & gRPC request rate, traffic share %, active in-flight requests, p50/p95 latency (`[30s]` window), errors by status, and Envoy direct cluster health/active gauges. |
| `scripts/load_generator.py`, `scripts/requirements-client.txt` | **New (A3)** | Strict open-loop fixed-rate client (`t0 + i/RPS` schedule, no waiting, no retries, `grpc.enable_retries=0`, single persistent gRPC channel, fresh UUID `x-trace-id` per request). Outputs console summary and JSON (`--output-json`) with per-second timeline. |
| `scripts/run_experiments.ps1` | **New (A3)** | Automates all 6 required experiments across HTTP and gRPC (`part-b`, `part-c`, `part-d1`, `part-d2-rr`, `part-d2-lr`, `part-d3` stop/start `replica-b` at `t=15s`/`35s`), swaps `envoy/active.yaml`, toggles `data/control/delay_B.ms`, and restores healthy `1:1:1` round-robin afterward. |
| `scripts/analyze_results.py` | **New (A3)** | Reads `results/*.json`, slices `logs/envoy.log` by each run's `[start_time_utc, end_time_utc]` window and `upstream_cluster`, computes actual A/B/C traffic shares, writes `results/summary_table.md`, and queries Elasticsearch (`attendance-logs-*/_search`) by `trace_id` for correlated Envoy+replica pairs. |
| `README.md`, `docs/A3_CHANGES.md`, `report/*` | **New (A3)** | Setup/experiment/recovery docs, this architecture & workflow guide, and Markdown/HTML/Word report templates. |

---

## 3. Workflows: How Everything Works & How Data Moves

### Workflow 1 — Request & Load-Balancing Data Flow (HTTP/1.1 & HTTP/2 gRPC)

```text
  scripts/load_generator.py (open-loop, t0 + i/RPS, no retries, UUID x-trace-id)
        │
        ├── HTTP/1.1 (GET /api/attendance/S001) ──► Envoy :8080 (http_listener, codec: AUTO)
        │                                                 │
        │                                                 ▼ (http_cluster: STATIC endpoints)
        │                                      ┌──────────┼──────────┐
        │                                      ▼          ▼          ▼
        │                                   A :8000    B :8000    C :8000
        │                                 (.11)      (.12)      (.13)
        │
        └── gRPC (1 TCP conn, GetAttendance) ─────► Envoy :9090 (grpc_listener, codec: HTTP2)
                                                          │
                                                          ▼ (grpc_cluster: HTTP/2 upstream)
                                               ┌──────────┼──────────┐
                                               ▼          ▼          ▼
                                            A :50051   B :50051   C :50051
                                          (.11)      (.12)      (.13)
```

1. **Client dispatch (`load_generator.py`):** Launches async tasks on an absolute clock (`base + i * (1.0 / rps)`). Slow responses never delay the next request, so server queueing appears directly in client p95 latency. Every request carries a fresh UUID `x-trace-id` header/metadata.
2. **Why gRPC uses HTTP/2 in Envoy (`envoy/generate_configs.py`):**
   * The gRPC client opens **one persistent TCP connection** (`channel.channel_ready()`) and sends all RPCs as multiplexed HTTP/2 streams.
   * If Envoy used a plain L4 `tcp_proxy`, Envoy would pick one backend when the TCP connection opened and send 100% of RPCs to that single replica.
   * Setting `codec_type: HTTP2` on `grpc_listener` and `HttpProtocolOptions` (`explicit_http_config.http2_protocol_options: {}`) on `grpc_cluster` makes Envoy terminate HTTP/2 at L7 and **route each individual unary RPC independently** across A, B, and C.
3. **How the 5 Envoy policies behave:**
   * **Part A/B (`envoy-part-a-single.yaml`):** Only `10.250.0.11` (`A`) is listed in `http_cluster` and `grpc_cluster`; `B` and `C` stay running and idle (`0%` traffic).
   * **Part C (`envoy-part-c-rr.yaml`):** `ROUND_ROBIN` across `A`, `B`, `C` with weights `1:1:1` (~`33.3%` each).
   * **Part D.1 (`envoy-part-d-weighted.yaml`):** `ROUND_ROBIN` with `load_balancing_weight` `2:1:1` (~`50% : 25% : 25%`), doubling A's arrival rate without adding CPU/DB capacity.
   * **Part D.2 (`envoy-part-d-least-request.yaml`):** `LEAST_REQUEST` (`choice_count: 2`, Power-of-Two-Choices) samples two endpoints per request and picks the one with fewer active in-flight requests—routing around slow Replica B when B holds active calls open.
   * **Part D.3 (`envoy-part-d-healthcheck.yaml`):** `ROUND_ROBIN` (`1:1:1`) with active probes (`interval: 2s`, `timeout: 1s`, `unhealthy_threshold: 2`, `healthy_threshold: 2`) hitting `GET /health` (`:8000`) for HTTP and `grpc.health.v1.Health/Check` (`:50051`) for gRPC. Stopping `replica-b` evicts it after 2 failed checks (`2–4s`); restarting it restores it after 2 passing checks (`2–4s`).

---

### Workflow 2 — Application Data & Shared State Movement

1. **Read & write path (`app/db.py`):** All three replica containers bind-mount the host `./data` directory to `/data`. Inside `/data/attendance.db`, SQLite runs in **WAL (Write-Ahead Logging)** mode with `PRAGMA busy_timeout=5000`, allowing concurrent reads across all replicas and serialized atomic writes.
2. **Duplicate prevention across replicas:** `attendance` defines `UNIQUE (student_id, class_date)`. If two identical write requests (`POST /api/attendance` or `MarkAttendance`) hit Replica A and Replica B concurrently, SQLite allows the first `INSERT` (`201` / `OK`) and raises `sqlite3.IntegrityError` on the second (`409 Conflict` / `ALREADY_EXISTS`).
3. **Shared vs. per-replica state classification (extending A2):**
   * **Application data** (`attendance` rows): **Shared** in `/data/attendance.db`.
   * **Idempotency / duplicate-prevention records**: **Shared** in SQLite (`UNIQUE(student_id, class_date)` in A3; `idempotency_keys` + `one_open_session_per_user` in A2).
   * **Rate-limit counters** (such as A2's `SlidingWindowRateLimiter` Python dict): **Per-replica in memory** unless backed by Redis/Envoy RLS—spreading requests across 3 replicas multiplies an in-memory limit of $R$ req/min to $3R$ req/min and causes inconsistent `RateLimit-Remaining` headers across weighted replicas.

---

### Workflow 3 — Metrics Flow (Direct Scraping to Prometheus & Grafana)

```text
  replica-a/b/c :8000/metrics ──(keep http_.*)──┐
  replica-a/b/c :8001/metrics ──(keep grpc_.*)──┼──► Prometheus (10.250.0.30:9091, every 2s)
  envoy         :9901/stats/prometheus ─────────┘         │
                                                          ▼ (PromQL, 30s rate/quantile window)
                                                   Grafana (10.250.0.40:3000, a3-envoy-lb)
```

1. **In-process instrumentation (`app/obs.py`):**
   * HTTP runs under **1 Gunicorn worker with 64 threads**, so `http_active_requests` and histograms in `obs.REGISTRY` reflect exact container concurrency.
   * gRPC runs a `ThreadPoolExecutor` with `ObservabilityInterceptor` and serves the same `obs.REGISTRY` over HTTP on `:8001`.
   * `obs.prime_metrics()` pre-creates zero-valued series on startup so idle replicas (`B` and `C` in Part B) appear as `0` instead of missing lines.
   * Only bounded labels (`replica`, `method`, `route`, `status`/`code`) are used—never `trace_id` or `student_id`.
2. **Direct scraping (`observability/prometheus.yml`):** Prometheus scrapes each container's static IP (`10.250.0.11`–`.13` and `.20`) directly rather than going through Envoy's `:8080` route (which would only sample whichever backend Envoy picked and hide idle replicas). `metric_relabel_configs` filters `http_.*` on `:8000` and `grpc_.*` on `:8001` to avoid duplicate series from the shared `prime_metrics()` call.
3. **Grafana (`observability/grafana/dashboards/a3-load-balancing.json`):** Queries Prometheus over a `[30s]` window for HTTP and gRPC request rates, traffic share %, active in-flight gauges, p50/p95 latencies, error rates, and Envoy cluster endpoint health/active counts.

---

### Workflow 4 — Logging & Trace-ID Correlation Flow

```text
  Client (x-trace-id: <UUID>)
     │
     ▼
  Envoy (:8080 / :9090) ──► writes JSON line to /logs/envoy.log
     │                        (includes trace_id, upstream_host, upstream_replica=%RESP(X-SERVED-BY)%)
     ▼
  Replica A/B/C ──────────► sets response header/metadata X-Served-By: <ID>
     │                      writes JSON line to /logs/replica-<ID>-attendance-{http,grpc}.log
     ▼
  Filebeat (10.250.0.60) ──► tails /logs/*.log (ndjson + float/int convert)
     │
     ▼
  Elasticsearch (10.250.0.50:9200, index: attendance-logs-YYYY.MM.DD)
     │
     ▼
  Kibana Discover (10.250.0.55:5601) ──► query: trace_id : "<UUID>" returns both Envoy & Replica events
```

1. **Header/metadata propagation:** `load_generator.py` attaches `x-trace-id: <UUID>`. Envoy forwards headers/metadata upstream, waits for the replica's response header/initial metadata `X-Served-By: <ID>`, and writes one JSON line to `/logs/envoy.log` containing both `trace_id` and `upstream_replica`.
2. **Filebeat normalization (`observability/filebeat.yml`):** Tails `/logs/envoy.log` and `/logs/replica-*.log`, promotes JSON keys to root (`ndjson` parser), and converts `duration_ms` (`float`) and `response_code` (`integer`) so Envoy's string log tokens never conflict with the replicas' numeric JSON fields in Elasticsearch.
3. **Correlation:** Querying `trace_id : "<UUID>"` in Kibana Discover (`http://localhost:5601`) or running `python scripts/analyze_results.py` returns the Envoy proxy event paired with the exact backend replica event.

---

### Workflow 5 — Fault Injection, Experiment Automation & Cross-Check

1. **Runtime delay injection (`app/obs.py`):** During Part D.2, `run_experiments.ps1` writes `200` to `data/control/delay_B.ms`. Replica B's `current_delay_ms()` checks that file every `0.5s` (no container restart needed) and sleeps `200 ms` inside `apply_delay()` on business handlers only—`/health` and `grpc.health.v1.Health` are never delayed, demonstrating that a slow replica still passes active health checks.
2. **Automated run sequence (`scripts/run_experiments.ps1`):** Runs all 6 configurations across HTTP and gRPC (`part-b`, `part-c`, `part-d1`, `part-d2-rr`, `part-d2-lr`, `part-d3` stopping `replica-b` at `15s` and restarting at `35s`), writes JSON summaries to `results/<run>_<iface>.json`, resets `delay_B.ms` to `0`, and restores healthy `1:1:1` round robin.
3. **Log & table verification (`scripts/analyze_results.py`):** Cross-checks each run's `[start_time_utc, end_time_utc]` window against `/logs/envoy.log`, separates failed `503`/`UF` attempts from handled `A/B/C` requests, builds `results/summary_table.md`, and prints the correlated HTTP/gRPC JSON pairs from Elasticsearch.

---

## 4. Quick-Start & Recovery Reference

```powershell
# 1. Install client dependencies & launch all 9 containers
pip install -r scripts/requirements-client.txt
Copy-Item envoy\envoy-part-a-single.yaml envoy\active.yaml -Force
docker compose up -d --build

# 2. One-time ILM policy, index template & Kibana Data View
./observability/elasticsearch/setup-ilm.sh   # or PowerShell REST calls in README.md

# 3. Run all 12 experiments (6 policies x HTTP & gRPC) + generate summary_table.md
.\scripts\run_experiments.ps1

# 4. Restore healthy 1:1:1 Round Robin with 0 ms delay
Set-Content -Path data\control\delay_B.ms -Value "0" -NoNewline -Encoding Ascii
docker compose start replica-b
Copy-Item envoy\envoy-part-c-rr.yaml envoy\active.yaml -Force
docker compose restart envoy
```
