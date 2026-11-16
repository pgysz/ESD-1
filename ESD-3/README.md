# Enterprise Software Development — Assignment 3: Load Balancing and Observability

Three identical replicas (`A`, `B`, `C`) of the A2 Attendance Service (HTTP + unary gRPC backed by a shared SQLite WAL database) sit behind an **Envoy** proxy (`v1.30`) and are monitored by **Prometheus**, **Grafana**, **Filebeat**, **Elasticsearch**, and **Kibana**.

---

## Project Layout

```text
a3/
├── app/
│   ├── attendance.proto          # Unary gRPC AttendanceService contract
│   ├── attendance_pb2*.py        # Generated protobuf/gRPC stubs
│   ├── db.py                     # Shared SQLite WAL database (/data/attendance.db)
│   ├── grpc_server.py            # gRPC server (:50051) + grpc.health.v1 + Prometheus (:8001)
│   ├── http_app.py               # Flask/Gunicorn HTTP server (:8000) + /health + /metrics
│   └── obs.py                    # Replica ID, JSON logging, Prometheus registry, delay injection
├── envoy/
│   ├── generate_configs.py       # Single-template generator for all 5 Envoy policies
│   ├── envoy-part-a-single.yaml  # Part A/B: 100% traffic to Replica A only
│   ├── envoy-part-c-rr.yaml      # Part C / D.2a: equal-weight ROUND_ROBIN (1:1:1)
│   ├── envoy-part-d-weighted.yaml      # Part D.1: weighted ROUND_ROBIN (2:1:1)
│   ├── envoy-part-d-least-request.yaml # Part D.2b: LEAST_REQUEST (P2C, 1:1:1)
│   ├── envoy-part-d-healthcheck.yaml   # Part D.3: ROUND_ROBIN + active HTTP/gRPC health checks
│   └── active.yaml               # Mounted into Envoy at /etc/envoy/envoy.yaml
├── observability/
│   ├── prometheus.yml            # Direct scrapes of replica-a/b/c (:8000, :8001) and envoy (:9901)
│   ├── filebeat.yml              # Harvests /logs/envoy.log + /logs/replica-*.log -> ES
│   ├── elasticsearch/
│   │   ├── ilm-policy.json       # 3-day log retention ILM policy
│   │   ├── index-template.json   # Explicit mappings for attendance-logs-*
│   │   └── setup-ilm.sh          # Applies ILM, template, and Kibana Data View
│   └── grafana/
│       ├── provisioning/
│       │   ├── datasources/datasource.yml
│       │   └── dashboards/dashboards.yml
│       └── dashboards/a3-load-balancing.json
├── scripts/
│   ├── load_generator.py         # Strict open-loop fixed-rate client (HTTP & gRPC, no retries)
│   ├── run_experiments.ps1       # Automated runner for Parts B, C, D.1, D.2a, D.2b, D.3
│   ├── analyze_results.py        # Computes Envoy log cross-check, Part D table & ES trace query
│   └── requirements-client.txt   # Host Python dependencies (aiohttp, grpcio)
├── report/
│   ├── Assignment3_Report.docx   # Word report matching A1/A2 format with screenshot boxes
│   ├── A3_Report.md              # Full assignment report (with screenshot placeholders)
│   └── A3_Report.html            # Print-to-PDF ready report with styled screenshot boxes
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
└── start.sh
```

> **Submission hygiene:** `.gitignore` excludes `data/`, `logs/`, `results/`, and `__pycache__/` so runtime SQLite volumes, logs, and dependencies are not committed or zipped unnecessarily.

---

## Service Endpoints & Static Network (`a3net` — `10.250.0.0/24`)

| Component | Static IP | Host Port(s) | Purpose |
| --- | --- | --- | --- |
| `replica-a` | `10.250.0.11` | — (internal `:8000`, `:50051`, `:8001`) | Replica `A` HTTP, gRPC, gRPC Prometheus |
| `replica-b` | `10.250.0.12` | — (internal `:8000`, `:50051`, `:8001`) | Replica `B` HTTP, gRPC, gRPC Prometheus |
| `replica-c` | `10.250.0.13` | — (internal `:8000`, `:50051`, `:8001`) | Replica `C` HTTP, gRPC, gRPC Prometheus |
| `envoy` | `10.250.0.20` | `8080` (HTTP), `9090` (gRPC), `9901` (Admin) | L7 HTTP/1.1 + HTTP/2 gRPC load balancer |
| `prometheus` | `10.250.0.30` | `9091` | Scrapes replicas + Envoy directly every `2s` |
| `grafana` | `10.250.0.40` | `3000` (`admin` / `admin`) | Provisioned dashboard `a3-envoy-lb` |
| `elasticsearch` | `10.250.0.50` | `9200` | Stores `attendance-logs-*` JSON logs |
| `kibana` | `10.250.0.55` | `5601` | Search & trace correlation UI (Discover) |
| `filebeat` | `10.250.0.60` | — | Ships `/logs/envoy.log` and `/logs/replica-*.log` |

---

## 1. Setup & Startup

### Install host client dependencies
```powershell
pip install -r scripts/requirements-client.txt
```

### Validate all 5 Envoy configurations (optional pre-flight)
```powershell
Get-ChildItem envoy\envoy-part-*.yaml | ForEach-Object {
    docker run --rm -v "${PWD}/envoy:/etc/envoy:ro" envoyproxy/envoy:v1.30-latest `
        envoy --mode validate -c "/etc/envoy/$($_.Name)"
}
```

### Build and start the full stack
```powershell
Copy-Item envoy\envoy-part-a-single.yaml envoy\active.yaml -Force
docker compose up -d --build
docker compose ps
```

Optional one-time ILM + index template + Kibana Data View setup (for 3-day retention and immediate Kibana Discover search):
```bash
./observability/elasticsearch/setup-ilm.sh
```
Or in PowerShell:
```powershell
Invoke-RestMethod -Method Put -Uri "http://localhost:9200/_ilm/policy/attendance-logs-policy" -ContentType "application/json" -InFile "observability/elasticsearch/ilm-policy.json"
Invoke-RestMethod -Method Put -Uri "http://localhost:9200/_index_template/attendance-logs-template" -ContentType "application/json" -InFile "observability/elasticsearch/index-template.json"
Invoke-RestMethod -Method Post -Uri "http://localhost:5601/api/data_views/data_view" -Headers @{ "kbn-xsrf" = "true" } -ContentType "application/json" -Body '{"data_view":{"title":"attendance-logs-*","name":"attendance-logs-*","timeFieldName":"@timestamp"}}'
```

Open the observability UIs:
- **Grafana:** <http://localhost:3000> (login `admin` / `admin`, or view directly via anonymous Viewer; dashboard **A3: Envoy Load Balancing & Per-Replica Observability (HTTP & gRPC)**)
- **Kibana:** <http://localhost:5601> (Discover Data View `attendance-logs-*`; filter with `trace_id : "<TRACE_ID>"`)
- **Prometheus:** <http://localhost:9091/targets> (verify all 7 targets are `UP`)
- **Envoy Admin:** <http://localhost:9901/clusters>

---

## 2. Automated Run (All Experiments)

Run all 6 experiments across both HTTP and gRPC (`50 RPS`, `60s` each = `3,000` requests per run), cross-check `/logs/envoy.log`, print the Part D summary table, and query Elasticsearch for correlated logs:

```powershell
.\scripts\run_experiments.ps1
```

Run a single experiment (for capturing individual Grafana screenshots):
```powershell
.\scripts\run_experiments.ps1 -Experiment part-b
.\scripts\run_experiments.ps1 -Experiment part-c
.\scripts\run_experiments.ps1 -Experiment part-d1
.\scripts\run_experiments.ps1 -Experiment part-d2-rr
.\scripts\run_experiments.ps1 -Experiment part-d2-lr
.\scripts\run_experiments.ps1 -Experiment part-d3
```

Re-run analysis on saved results at any time:
```powershell
python scripts/analyze_results.py
```

---

## 3. Manual Step-by-Step Experiment Commands

### Part A & Part B — Single Replica Baseline (`A` only)
```powershell
# Verify duplicate prevention across HTTP writes (201 Created, then 409 Conflict)
curl.exe -i -X POST http://localhost:8080/api/attendance `
  -H "Content-Type: application/json" `
  -H "X-Trace-Id: test-write-001" `
  -d '{"student_id":"S001","class_date":"2026-11-01","status":"present"}'

# Run Part B baseline (A only)
Copy-Item envoy\envoy-part-a-single.yaml envoy\active.yaml -Force
docker compose restart envoy
python scripts/load_generator.py --interface http --rps 50 --duration 60 --output-json results/part-b_http.json
python scripts/load_generator.py --interface grpc --rps 50 --duration 60 --output-json results/part-b_grpc.json
```

### Part B — Kibana / Elasticsearch Trace Correlation Query
Pick a `Sample trace_id` printed by `load_generator.py` (or `first_trace_id` in `results/part-b_http.json` / `part-b_grpc.json`):
- **In Kibana Discover (`http://localhost:5601`):**
  ```text
  trace_id : "<TRACE_ID>"
  ```
- **Via Elasticsearch REST API (PowerShell):**
```powershell
$TRACE_ID = (Get-Content results/part-b_http.json | ConvertFrom-Json).first_trace_id
Invoke-RestMethod -Method Post -Uri "http://localhost:9200/attendance-logs-*/_search" `
  -ContentType "application/json" `
  -Body (@{ size = 10; sort = @(@{ "@timestamp" = "asc" }); query = @{ term = @{ "trace_id" = $TRACE_ID } } } | ConvertTo-Json -Depth 5) |
  ConvertTo-Json -Depth 10
```
Or with `curl.exe` / bash:
```bash
curl -s -X POST "http://localhost:9200/attendance-logs-*/_search?pretty" \
  -H "Content-Type: application/json" \
  -d '{"size":10,"sort":[{"@timestamp":"asc"}],"query":{"term":{"trace_id.keyword":"<TRACE_ID>"}}}'
```

### Part C — Equal-Weight Round Robin (`1:1:1`)
```powershell
Copy-Item envoy\envoy-part-c-rr.yaml envoy\active.yaml -Force
docker compose restart envoy
python scripts/load_generator.py --interface http --rps 50 --duration 60 --output-json results/part-c_http.json
python scripts/load_generator.py --interface grpc --rps 50 --duration 60 --output-json results/part-c_grpc.json
```

### Part D.1 — Weighted Round Robin (`A:B:C = 2:1:1`)
```powershell
Copy-Item envoy\envoy-part-d-weighted.yaml envoy\active.yaml -Force
docker compose restart envoy
python scripts/load_generator.py --interface http --rps 50 --duration 60 --output-json results/part-d1_http.json
python scripts/load_generator.py --interface grpc --rps 50 --duration 60 --output-json results/part-d1_grpc.json
```

### Part D.2 — Round Robin vs. Least Request with `200 ms` Delay on Replica `B`
```powershell
# Inject 200 ms fixed delay on Replica B (no container restart required)
Set-Content -Path data\control\delay_B.ms -Value "200" -NoNewline -Encoding Ascii

# D.2a: Round Robin (1:1:1) with slow Replica B
Copy-Item envoy\envoy-part-c-rr.yaml envoy\active.yaml -Force
docker compose restart envoy
python scripts/load_generator.py --interface http --rps 50 --duration 60 --output-json results/part-d2-rr_http.json
python scripts/load_generator.py --interface grpc --rps 50 --duration 60 --output-json results/part-d2-rr_grpc.json

# D.2b: Least Request (P2C, 1:1:1) with slow Replica B
Copy-Item envoy\envoy-part-d-least-request.yaml envoy\active.yaml -Force
docker compose restart envoy
python scripts/load_generator.py --interface http --rps 50 --duration 60 --output-json results/part-d2-lr_http.json
python scripts/load_generator.py --interface grpc --rps 50 --duration 60 --output-json results/part-d2-lr_grpc.json

# Clear injected delay
Set-Content -Path data\control\delay_B.ms -Value "0" -NoNewline -Encoding Ascii
```

### Part D.3 — Failure and Recovery with Active Health Checks
Health-check parameters in `envoy/envoy-part-d-healthcheck.yaml`:
- `interval: 2s`, `timeout: 1s`, `unhealthy_threshold: 2`, `healthy_threshold: 2`
- HTTP probe: `GET /health` on `:8000`
- gRPC probe: `grpc.health.v1.Health/Check` on `:50051`

```powershell
Set-Content -Path data\control\delay_B.ms -Value "0" -NoNewline -Encoding Ascii
Copy-Item envoy\envoy-part-d-healthcheck.yaml envoy\active.yaml -Force
docker compose restart envoy
```
Run `.\scripts\run_experiments.ps1 -Experiment part-d3` (or start `load_generator.py` for 60s and run `docker compose stop replica-b` at `t=15s`, `docker compose start replica-b` at `t=35s`).

---

## 4. Recovery & Cleanup Commands

### Restore healthy Part C (`1:1:1` round-robin, `0 ms` delay, all replicas up)
```powershell
Set-Content -Path data\control\delay_B.ms -Value "0" -NoNewline -Encoding Ascii
docker compose start replica-b
Copy-Item envoy\envoy-part-c-rr.yaml envoy\active.yaml -Force
docker compose restart envoy
```

### Stop the stack (preserve data/volumes) or full teardown
```powershell
docker compose down          # stop containers, preserve ES/Grafana volumes
docker compose down -v       # stop containers and delete named volumes
```

---

## Reused Work & Citations
- Extends the Assignment 2 **Attendance Service** (HTTP REST endpoints + unary gRPC service + A1/A2 Prometheus/Grafana/Filebeat/Elasticsearch observability stack).
- Envoy load balancing policies (`ROUND_ROBIN`, `LEAST_REQUEST`) and active health checks follow the official Envoy v1.30 documentation (`HttpConnectionManager`, `Cluster`, `HealthCheck`).
