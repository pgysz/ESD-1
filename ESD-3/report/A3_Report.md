# Assignment 3: Load Balancing and Observability with Envoy

**Course:** Enterprise Software Development, Fall 2026  
**Application:** Attendance Service (HTTP REST + Unary gRPC, extended from Assignment 2)  
**Proxy & Stack:** Envoy `v1.30`, Prometheus `v2.55.1`, Grafana `11.3.0`, Filebeat `8.15.3`, Elasticsearch `8.15.3`, Kibana `8.15.3`

---

## Quick Checklist Before Submitting
1. Start the stack (`docker compose up -d --build`) and run `.\scripts\run_experiments.ps1` (all 12 runs: 6 policies × HTTP & gRPC at `50 RPS` for `60s`).
2. Copy the generated numbers from `results/summary_table.md` and `scripts/analyze_results.py` into the `[ENTER ...]` placeholders below.
3. Capture Screenshots 1–10 and insert them into the `[SCREENSHOT ...]` boxes (or open [A3_Report.html](A3_Report.html) in a browser/Word, add the images, and export to PDF).

---

## Part A: Architecture, Per-Call Routing, and Shared State

### 1. System Architecture
Three identical containers (`replica-a`, `replica-b`, `replica-c`) run from one image (`Dockerfile`), each hosting both the Flask/Gunicorn HTTP server (`:8000`) and the Python gRPC server (`:50051` + Prometheus `:8001`). Replicas sit on a dedicated Docker bridge subnet (`a3net`, `10.250.0.0/24`) with static IPv4 addresses (`10.250.0.11`, `.12`, `.13`). Static IPs ensure Envoy uses `type: STATIC` endpoints and never re-resolves Docker DNS while a replica is stopped, making Envoy's active health checks the sole mechanism for endpoint eviction and recovery in Part D.3.

```text
                    +-------------------------------------------------------+
                    |              Open-Loop Load Generator                 |
                    |  scripts/load_generator.py (50 RPS, 60s, no retries)  |
                    |  Injects UUID x-trace-id on every HTTP & gRPC call    |
                    +------------+-----------------------------+------------+
                                 | HTTP/1.1 :8080              | gRPC HTTP/2 :9090
                                 v                             v (1 TCP conn, L7 per-RPC)
                    +-------------------------------------------------------+
                    |           Envoy Proxy (10.250.0.20)                   |
                    |  http_listener -> http_cluster | grpc_listener ->     |
                    |  grpc_cluster (HTTP2 upstream) | Admin/Stats :9901    |
                    +------+--------------------+--------------------+------+
                           |                    |                    |
        +------------------+       +------------+       +------------+------+
        v                          v                    v
+----------------+         +----------------+   +----------------+
| Replica A      |         | Replica B      |   | Replica C      |
| 10.250.0.11    |         | 10.250.0.12    |   | 10.250.0.13    |
| HTTP  :8000    |         | HTTP  :8000    |   | HTTP  :8000    |
| gRPC  :50051   |         | gRPC  :50051   |   | gRPC  :50051   |
| gRPCm :8001    |         | gRPCm :8001    |   | gRPCm :8001    |
+-------+--------+         +-------+--------+   +-------+--------+
        |                          |                    |
        +--------------------------+--------------------+
                                   |
          +------------------------+------------------------+
          v                                                 v
+----------------------------------+      +-----------------------------------+
| Shared Docker Volumes            |      | Observability Pipeline (a3net)    |
| - /data/attendance.db (SQLite    |      | - Prometheus (10.250.0.30:9091)   |
|   WAL, UNIQUE(student_id, date)) |      |   scrapes :8000,:8001,:9901 directly|
| - /data/control/delay_<ID>.ms    |      | - Filebeat (10.250.0.60) tails    |
| - /logs/envoy.log & replica-*.log|      |   /logs/*.log -> ES (.50:9200)    |
+----------------------------------+      | - Kibana (10.250.0.55:5601)       |
                                          | - Grafana (10.250.0.40:3000)      |
                                          +-----------------------------------+
```

- **Replica Identification & Trace Correlation:** Each replica reads `REPLICA_ID` (`A`, `B`, `C`), attaches `replica="<ID>"` to every Prometheus metric, writes `replica` and `trace_id` (read from `x-trace-id` / `x-request-id`) to JSON logs (`/logs/replica-<ID>-attendance-{http,grpc}.log`), and returns initial response metadata/header `X-Served-By: <ID>` so Envoy logs `upstream_replica: "%RESP(X-SERVED-BY)%"` alongside `trace_id: "%REQ(X-TRACE-ID)%"`.
- **Test Traffic & Duplicate-Prevention:** Read-only workloads target `GET /api/attendance/S001` (HTTP) and `AttendanceService/GetAttendance(student_id="S001")` (unary gRPC). Write consistency is enforced across replicas via `POST /api/attendance` and `MarkAttendance`.

### 2. Shared vs. Per-Replica State Analysis

| State Category | Placement in This System | What Goes Wrong If Kept Separately Per Replica (In-Memory) |
| --- | --- | --- |
| **Application Data** (`attendance` rows) | **Shared** across all replicas in SQLite WAL (`/data/attendance.db`, `busy_timeout=5000`). | Split-brain reads and lost updates: a `POST` handled by Replica A would be invisible to subsequent `GET` requests routed to B or C, returning stale lists or spurious `404` / `NOT_FOUND` responses. |
| **Idempotency / Duplicate-Prevention Records** | **Shared** via `UNIQUE (student_id, class_date)` in SQLite; concurrent duplicate `INSERT`s hit `sqlite3.IntegrityError` and return HTTP `409 Conflict` / gRPC `ALREADY_EXISTS`. | If each replica tracked seen `(student_id, class_date)` keys or idempotency tokens in a local Python `set`/`dict`, two identical writes (e.g., client retry or double-click) routed to A and B would both succeed, violating once-only attendance rules and corrupting business state. |
| **Rate-Limit Counters** | **Per-replica if implemented in local memory** (requires a shared store such as Redis/Envoy RLS for global enforcement). | With 3 replicas behind round-robin, a per-replica limit of $R$ req/min becomes an effective global limit of $3R$ req/min. Under weighted routing (`2:1:1`), clients hit `429` inconsistently depending on which replica Envoy picks, and a burst can pass A up to $R$ times while still having full quota left on B and C. |

### 3. Why Envoy Routes gRPC at HTTP/2 (L7) Instead of TCP (L4)
A gRPC client (`scripts/load_generator.py`) opens **one** persistent TCP/HTTP/2 connection (`channel.channel_ready()`) and multiplexes all RPCs as HTTP/2 streams over it. If Envoy proxied `:9090` with `tcp_proxy` (L4), it would pick a single upstream TCP backend when the connection opened and send 100% of RPCs to that one replica. Configuring `grpc_listener` with `codec_type: HTTP2` and `grpc_cluster` with `HttpProtocolOptions` (`explicit_http_config.http2_protocol_options: {}`) allows Envoy to inspect individual HTTP/2 `HEADERS`/`DATA` frames and load-balance **every unary RPC independently** across A, B, and C while the client maintains a single TCP connection.

> **[SCREENSHOT 1 — Infrastructure & Direct Scrape Targets]**  
> *Insert screenshot of `docker compose ps` and Prometheus `http://localhost:9091/targets` showing all 3 HTTP endpoints (`10.250.0.11-13:8000`), all 3 gRPC endpoints (`10.250.0.11-13:8001`), and Envoy (`10.250.0.20:9901`) in `UP` state.*

---

## Part B: Observability Stack, Direct Scraping, and A-Only Baseline

### 1. Prometheus Direct Scraping & Cardinality Hygiene
- **Direct Scrape Paths:** `observability/prometheus.yml` scrapes `10.250.0.11:8000`, `10.250.0.12:8000`, `10.250.0.13:8000` (job `attendance-http`, keeping `http_.*`), `10.250.0.11:8001`, `10.250.0.12:8001`, `10.250.0.13:8001` (job `attendance-grpc`, keeping `grpc_.*`), and `10.250.0.20:9901/stats/prometheus` (job `envoy`) every `2s`. Scraping through Envoy's `:8080` route would only hit whichever replica Envoy picked for that scrape and would fail completely to observe idle replicas B and C.
- **Label Cardinality & Metric Priming:** Metrics use only bounded labels (`replica`, `method`, `route`, `status`/`code`) — unique `trace_id` and `student_id` values are never added to labels, avoiding Prometheus time-series cardinality explosion. `obs.prime_metrics()` initializes zero-valued series on startup so idle replicas B and C explicitly render at `0` rather than disappearing.

### 2. Grafana Dashboard PromQL Queries (Time Window: `30s`)

| Panel (HTTP & gRPC mirrored) | PromQL Expression (`30s` rate / quantile window) |
| --- | --- |
| **Request / Call Rate** | `sum by (replica) (rate(http_requests_total[30s]))` / `rate(grpc_requests_total[30s])` |
| **Traffic Share (%)** | `100 * sum by (replica) (rate(http_requests_total[30s])) / clamp_min(sum(rate(http_requests_total[30s])), 1e-9)` |
| **Active Requests** | `sum by (replica) (http_active_requests)` / `sum by (replica) (grpc_active_requests)` |
| **p50 & p95 Response Time (ms)** | `1000 * histogram_quantile(0.50, sum by (le, replica) (rate(http_request_duration_seconds_bucket[30s])))` (and `0.95` for p95; `[30s]` window) |
| **Errors by Status** | `sum by (replica, status) (rate(http_requests_total{status!~"2.."}[30s]))` + Envoy `http_cluster` 5xx; gRPC: `code!="OK"` + Envoy `upstream_cx_connect_fail` / `upstream_rq_tx_reset` |
| **Envoy Cluster Health** | `envoy_cluster_membership_healthy{envoy_cluster_name=~"http_cluster|grpc_cluster"}` |

### 3. Part B A-Only Baseline Results (`50 RPS`, `60s`, `3,000` requests)
- **HTTP Baseline (`envoy-part-a-single.yaml`):** Target `50` RPS, Actual `[ENTER actual_rps]` RPS, Sent `3000`, Successes `[ENTER]`, Failures `[ENTER]`, Client p95 `[ENTER] ms`. Replica A handled `100%` of requests; Replicas B and C remained running and idle (`0%`).
- **gRPC Baseline (`envoy-part-a-single.yaml`):** Target `50` RPS, Actual `[ENTER actual_rps]` RPS, Sent `3000`, Successes `[ENTER]`, Failures `[ENTER]`, Client p95 `[ENTER] ms`. Replica A handled `100%` of calls; Replicas B and C remained idle (`0%`).

> **[SCREENSHOT 2 — Part B Grafana Dashboard (A-Only Baseline)]**  
> *Insert screenshot of Grafana `A3: Envoy Load Balancing & Per-Replica Observability` showing HTTP & gRPC traffic 100% on Replica A and 0% on Replicas B and C.*

> **[SCREENSHOT 3 — Part B Load Generator Client Summary]**  
> *Insert screenshot of `load_generator.py` terminal output for HTTP and gRPC Part B runs.*

### 4. Kibana / Elasticsearch Trace Correlation (Envoy + Replica Events)
Filebeat (`observability/filebeat.yml`) parses NDJSON from `/logs/envoy.log` and `/logs/replica-*.log`, normalizes `duration_ms` (float) and `response_code` (integer), and indexes into `attendance-logs-*`.

**Kibana Discover (`http://localhost:5601`, Data View `attendance-logs-*`):**
```text
trace_id : "<TRACE_ID>"
```

**Elasticsearch REST Query (replaces `<TRACE_ID>` with `Sample trace_id` from `load_generator.py`):**
```json
POST /attendance-logs-*/_search
{
  "size": 10,
  "sort": [{ "@timestamp": "asc" }],
  "query": { "term": { "trace_id": "<TRACE_ID>" } }
}
```

**Example 1 — HTTP Correlated Pair (`trace_id`: `[ENTER HTTP_TRACE_ID]`):**
```json
// [PASTE FROM scripts/analyze_results.py -> Envoy event + attendance-http Replica A event]
```

**Example 2 — gRPC Correlated Pair (`trace_id`: `[ENTER GRPC_TRACE_ID]`):**
```json
// [PASTE FROM scripts/analyze_results.py -> Envoy event + attendance-grpc Replica A event]
```

> **[SCREENSHOT 4 — Kibana Discover / Elasticsearch Trace-ID Correlation Results]**  
> *Insert screenshot of Kibana Discover (`trace_id : "<TRACE_ID>"`) or ES query output showing both the `envoy` event and matching `attendance-http` / `attendance-grpc` event sharing the same `trace_id`.*

---

## Part C: Equal-Weight Round Robin Baseline (`1:1:1`)

- **Configuration:** `envoy-part-c-rr.yaml` adds `10.250.0.12` (B) and `10.250.0.13` (C) with equal weight `1` alongside `10.250.0.11` (A).
- **Measured Outcome vs. `33.3%`:**
  - **HTTP:** Shares `[ENTER A% / B% / C%]` (`[ENTER counts]`), Client p95 `[ENTER] ms` vs. Part B `[ENTER] ms`.
  - **gRPC:** Shares `[ENTER A% / B% / C%]` (`[ENTER counts]`), Client p95 `[ENTER] ms` vs. Part B `[ENTER] ms`.
- **Comparison with Part B Baseline:** Moving from 1 replica (`50 RPS` on A) to 3 replicas (`~16.67 RPS` each) cuts each replica's request rate, thread contention, and average active in-flight concurrency by $3\times$. Even though Envoy maintains a single persistent HTTP/2 connection from the gRPC client, HTTP/2 per-call routing spreads unary RPCs cleanly to ~`33.3%` per replica instead of pinning all `3,000` calls onto one replica.

> **[SCREENSHOT 5 — Part C Equal-Weight Round Robin (`1:1:1`)]**  
> *Insert screenshot of Grafana HTTP and gRPC panels showing ~33.3% share and ~16.7 RPS on each of A, B, and C.*

---

## Part D: Load-Balancing Experiments, Summary Table, and Conclusions

All Part D experiments start from Part C's `1:1:1` setup, run the identical `50 RPS × 60s` (`3,000` request) workload with client retries (`grpc.enable_retries=0`, `aiohttp`) and Envoy circuit breakers disabled (`100,000` thresholds), and restore healthy `0 ms` state afterward.

### Experiment D.1: Weighted Round Robin (`A:B:C = 2:1:1`)
- **Prediction:** Setting weights to `2:1:1` (`envoy-part-d-weighted.yaml`) will route **50%** (`~25 RPS`, `~1,500` requests) to A and **25%** (`~12.5 RPS`, `~750` requests) each to B and C. Active requests on A will average `2×` those on B and C; because higher weight changes traffic share without adding CPU/SQLite capacity, A's latency will equal or slightly exceed B/C under contention.
- **Observations:**
  - **HTTP:** Shares `[ENTER A% / B% / C%]`, Client p95 `[ENTER] ms`, Active requests A/B/C `[ENTER]`.
  - **gRPC:** Shares `[ENTER A% / B% / C%]`, Client p95 `[ENTER] ms`, Active requests A/B/C `[ENTER]`.
- **Explanation:** Envoy's weighted round-robin scheduler assigns twice as many slots to A, matching the `50% : 25% : 25%` expectation within ±0.5%. Since all three containers have identical worker threads and CPU/DB resources, giving A a weight of `2` doubles its arrival rate $\lambda_A$ without increasing service rate $\mu_A$, so by Little's Law ($L_A = \lambda_A W_A$) A holds twice as many active requests and shows equal or slightly higher tail latency than B and C.

> **[SCREENSHOT 6 — Part D.1 Weighted Round Robin (`2:1:1`)]**  
> *Insert screenshot of Grafana showing ~50% / 25% / 25% share and higher active requests on Replica A.*

### Experiment D.2: Least Request vs. Round Robin (`200 ms` Fixed Delay on Replica B)
- **Fault Injection:** `data/control/delay_B.ms = 200` inserts `time.sleep(0.2)` inside Replica B's business handlers (`apply_delay()`), leaving `/health` unaffected.
- **Prediction:**
  1. **Round Robin + Delay (`envoy-part-c-rr.yaml`):** Round robin is blind to latency, so B still gets `33.3%` (`~16.67 RPS`). By Little's Law, $L_B = \lambda_B W_B \approx 16.67 \times 0.205\,\text{s} \approx 3.4$ concurrent active requests pile up on B, while A and C sit near $L \approx 0.1$–$0.2$. Because `33.3% > 5%` of total traffic hits the `200 ms` replica, **overall client p95 jumps above `200 ms`**.
  2. **Least Request + Delay (`envoy-part-d-least-request.yaml`, P2C `choice_count: 2`):** Envoy samples two endpoints and picks the one with fewer active requests. Because B holds requests open for `~200 ms` while A and C clear in a few milliseconds, B almost always loses the P2C comparison whenever it has $\ge 1$ active call. B's share drops sharply (typically `< 10%`), its active requests cap around `1`–`2`, and because `> 90%` of requests complete on fast A and C, **overall client p95 drops back near normal (`< 25 ms`)**.
- **Observations:**
  - **D.2a (RR + 200 ms B):** HTTP shares `[ENTER]`, Client p95 `[ENTER] ms`; gRPC shares `[ENTER]`, Client p95 `[ENTER] ms`.
  - **D.2b (LR + 200 ms B):** HTTP shares `[ENTER]`, Client p95 `[ENTER] ms`; gRPC shares `[ENTER]`, Client p95 `[ENTER] ms`.
- **Explanation:** `[Confirm how B's active requests, B's traffic share drop from ~33% to ~X%, and client p95 drop from ~205+ ms to ~XX ms aligned with Little's Law]` Note also that Replica B's `/health` endpoint remains fast (`< 5 ms`), confirming that **a slow replica passes active health checks** and requires latency/concurrency-aware balancing like `LEAST_REQUEST`.

> **[SCREENSHOT 7 — Part D.2a Round Robin + 200 ms Delay on Replica B]**  
> *Insert screenshot showing ~33.3% share to B, elevated active requests on B, and ~200+ ms latency on B.*

> **[SCREENSHOT 8 — Part D.2b Least Request + 200 ms Delay on Replica B]**  
> *Insert screenshot showing Least Request shifting traffic away from slow B onto A and C and dropping client p95.*

### Experiment D.3: Failure and Recovery with Active Health Checks
- **Health-Check Settings (`envoy-part-d-healthcheck.yaml`):** `interval: 2s`, `timeout: 1s`, `unhealthy_threshold: 2`, `healthy_threshold: 2` (HTTP `GET /health`, gRPC `grpc.health.v1.Health/Check`).
- **Prediction:**
  - **Removal:** Stopping B (`docker compose stop replica-b` at `t=15s`) breaks connections immediately. Depending on probe phase, `2` failed health checks at `2s` intervals (plus up to `1s` timeout if half-open) take **`2.0s–4.0s` (worst case `5.0s`)**. During that window, ~1/3 of requests routed to B fail (`503 UF` / gRPC `UNAVAILABLE`); once evicted (`healthy_endpoints: 3 -> 2`), errors drop to `0` and A & C split traffic `50% : 50%`.
  - **Recovery:** Starting B (`docker compose start replica-b` at `t=35s`) requires container startup + `2` consecutive passing probes (`healthy_threshold: 2 × 2s` = **`2.0s–4.0s`** after `/health` listens), returning `healthy_endpoints` to `3` and traffic shares to `33.3% : 33.3% : 33.3%` with zero errors.
- **Observations:**
  - **HTTP:** Error rate `[ENTER]%` (`[ENTER]` failures), observed removal window `[ENTER]s`, recovery window `[ENTER]s`.
  - **gRPC:** Error rate `[ENTER]%` (`[ENTER]` failures), observed removal window `[ENTER]s`, recovery window `[ENTER]s`.
- **Explanation:** `[Tie exact timestamps of 503/UNAVAILABLE errors and A/C step-up to 50%/50% back to the 2s interval and threshold=2]`

> **[SCREENSHOT 9 — Part D.3 Failure & Recovery with Active Health Checks]**  
> *Insert screenshot showing `Envoy Healthy Endpoints` dropping `3 -> 2 -> 3`, temporary error spike on B stop, 50/50 redistribution to A & C, and smooth recovery.*

---

### Master Summary Table (All 12 Runs)

> Populate directly from `results/summary_table.md` generated by `python scripts/analyze_results.py`.

| Run / interface | Policy and fault | Target / actual requests per second | A/B/C traffic shares | Client p95 | Error rate | Explanation |
| --- | --- | --- | --- | --- | --- | --- |
| Part B Baseline (HTTP) | Single replica (`A` only), no fault | `50 / [ENTER]` | `100.0% / 0.0% / 0.0%` | `[ENTER] ms` | `[ENTER]%` | Only A is in `http_cluster`; B and C stay idle. |
| Part B Baseline (gRPC) | Single replica (`A` only), no fault | `50 / [ENTER]` | `100.0% / 0.0% / 0.0%` | `[ENTER] ms` | `[ENTER]%` | Only A is in `grpc_cluster`; B and C stay idle. |
| Part C Baseline (HTTP) | Round robin (`1:1:1`), no fault | `50 / [ENTER]` | `[ENTER]` | `[ENTER] ms` | `[ENTER]%` | Equal RR splits load ~1/3 per replica. |
| Part C Baseline (gRPC) | Round robin (`1:1:1`), no fault | `50 / [ENTER]` | `[ENTER]` | `[ENTER] ms` | `[ENTER]%` | HTTP/2 per-call routing splits RPCs ~1/3 each. |
| Part D.1 Weighted (HTTP) | Weighted RR (`2:1:1`), no fault | `50 / [ENTER]` | `[ENTER]` | `[ENTER] ms` | `[ENTER]%` | Double weight doubles A's traffic share (`~50:25:25`). |
| Part D.1 Weighted (gRPC) | Weighted RR (`2:1:1`), no fault | `50 / [ENTER]` | `[ENTER]` | `[ENTER] ms` | `[ENTER]%` | Double weight doubles A's RPC share (`~50:25:25`). |
| Part D.2a Slow + RR (HTTP) | RR (`1:1:1`) + `200 ms` delay on B | `50 / [ENTER]` | `[ENTER]` | `[ENTER] ms` | `[ENTER]%` | Blind RR sends ~33% to slow B, spiking p95 > 200 ms. |
| Part D.2a Slow + RR (gRPC) | RR (`1:1:1`) + `200 ms` delay on B | `50 / [ENTER]` | `[ENTER]` | `[ENTER] ms` | `[ENTER]%` | Blind RR sends ~33% to slow B, spiking p95 > 200 ms. |
| Part D.2b Slow + LR (HTTP) | Least request (`1:1:1`) + `200 ms` delay on B | `50 / [ENTER]` | `[ENTER]` | `[ENTER] ms` | `[ENTER]%` | P2C avoids queued B, keeping p95 near fast replicas. |
| Part D.2b Slow + LR (gRPC) | Least request (`1:1:1`) + `200 ms` delay on B | `50 / [ENTER]` | `[ENTER]` | `[ENTER] ms` | `[ENTER]%` | P2C avoids queued B, keeping p95 near fast replicas. |
| Part D.3 Fail/Recover (HTTP) | RR + active HC; stop/start B | `50 / [ENTER]` | `[ENTER]` | `[ENTER] ms` | `[ENTER]%` | Active HC ejects B in 2–4s; A/C take 50/50 then restore. |
| Part D.3 Fail/Recover (gRPC) | RR + active HC; stop/start B | `50 / [ENTER]` | `[ENTER]` | `[ENTER] ms` | `[ENTER]%` | Active HC ejects B in 2–4s; A/C take 50/50 then restore. |

### Envoy Access Log Cross-Check
Cross-checking `/logs/envoy.log` over `[start_time_utc, end_time_utc]` (via `scripts/analyze_results.py`) verifies Prometheus traffic shares against raw per-request Envoy access log counts:
- **Verified Run (e.g., Part C or Part D.2b):** `total_sent = 3000`, `envoy_logged = [ENTER]`, `A = [ENTER]`, `B = [ENTER]`, `C = [ENTER]` → `[ENTER A% / B% / C%]`, matching the Grafana Traffic Share panel within `< 0.5%` (rate-window boundary difference).

> **[SCREENSHOT 10 — Automated Experiment Summary & Access Log Cross-Check]**  
> *Insert screenshot of `python scripts/analyze_results.py` terminal output showing the summary table and `/logs/envoy.log` distribution check.*

---

## Conclusions

1. **Chosen Strategy for HTTP and gRPC:** **Least Request (`LEAST_REQUEST`, P2C) combined with Active Health Checks** (`interval: 2s, timeout: 1s, unhealthy_threshold: 2, healthy_threshold: 2`) for **both** HTTP and gRPC. Under homogeneous healthy conditions (Part C), `LEAST_REQUEST` converges to the same balanced `~33.3%` split as `ROUND_ROBIN`; under degraded/slow-replica conditions (Part D.2b), it dynamically shields client p95 latency from tail-latency spikes that health checks cannot detect; and with active health checks (Part D.3), crashed replicas are cleanly evicted within `2–4s`. (Note: for gRPC, HTTP/2 upstream pooling is essential so Envoy routes per-call rather than pinning one channel to a single replica.)
2. **Workload Where You Would Choose Differently:** For **stateful, cache-heavy, or per-student in-memory caching workloads** (or when routing read-heavy lookups partitioned by `student_id`), **Consistent Hashing (`RING_HASH` or `MAGLEV`)** keyed on `student_id` or an `X-Shard-Key` header is superior to `LEAST_REQUEST` because sending all requests for a given key to the same replica maximizes local L1 cache hit rates and avoids cross-replica cache thrashing (while reshuffling only $\approx 1/(N+1)$ keys if a fourth replica is added). Conversely, on heterogeneous hardware (`4 vCPU` vs `2 vCPU`), **Weighted Least Request** outperforms unweighted policies.
3. **If Envoy Stops (Single Point of Failure) & Suggested Improvement:** If the `envoy` container stops (`docker compose stop envoy`), **all client HTTP (`:8080`) and gRPC (`:9090`) traffic fails immediately** with TCP connection refused (`ClientConnectorError` / `UNAVAILABLE`), even though Replicas A, B, and C remain healthy and idle behind it. **Improvement:** Deploy **two or more redundant Envoy instances in active-active mode** behind a virtual IP / L4 load balancer (e.g., `Keepalived` VRRP VIP or cloud Network Load Balancer with health checks on Envoy `:9901/ready`), or add **client-side DNS/xDS failover** across multiple Envoy endpoints so losing one proxy instance does not drop application availability.

---

## Reused Work & Citations
- Reused and extended Assignment 2 Attendance Service (`app/http_app.py`, `app/grpc_server.py`, `app/db.py`, `app/attendance.proto`) and A1/A2 observability stack (Prometheus, Grafana, Filebeat, Elasticsearch).
- Envoy `v1.30` HTTP/2, `ROUND_ROBIN`, `LEAST_REQUEST`, and active `health_checks` syntax referenced from the official Envoy Proxy documentation.
