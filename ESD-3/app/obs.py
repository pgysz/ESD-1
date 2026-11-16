"""Shared instrumentation for the HTTP (Flask) and gRPC servers.

Everything A3 needs from the application lives here so it can be ported to the real
A2 app with a few lines:

* replica identity  - REPLICA_ID env var ("A" by default), added to every log line and
                      as a static `replica` label on every Prometheus metric
* JSON logging      - one JSON object per line to stdout and /logs/replica-<ID>-<svc>.log
* metrics           - http_* / grpc_* counters, histograms and in-flight gauges.
                      Labels are replica, method/route/status only: NO unique IDs.
* trace propagation - helpers to read x-trace-id / x-request-id forwarded by Envoy
* injectable delay  - INJECT_DELAY_MS env var, or a runtime toggle file
                      /data/control/delay_<ID>.ms (re-read every 0.5 s, no restart)
"""
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

REPLICA_ID = os.getenv("REPLICA_ID", "A")
DATA_DIR = os.getenv("DATA_DIR", "/data")
LOG_DIR = os.getenv("LOG_DIR", "/logs")
INJECT_DELAY_MS = int(os.getenv("INJECT_DELAY_MS", "0"))

# A dedicated registry: only our metrics are exported, and every one carries `replica`.
REGISTRY = CollectorRegistry()

# Buckets chosen so the 200 ms fault-injection delay falls between resolvable bounds.
BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.75, 1.0, 2.5, 5.0)

HTTP_REQUESTS = Counter("http_requests_total", "HTTP requests handled",
                        ["replica", "method", "route", "status"], registry=REGISTRY)
HTTP_LATENCY = Histogram("http_request_duration_seconds", "HTTP request latency in seconds",
                         ["replica", "method", "route"], buckets=BUCKETS, registry=REGISTRY)
HTTP_ACTIVE = Gauge("http_active_requests", "In-flight HTTP requests",
                    ["replica"], registry=REGISTRY)

GRPC_REQUESTS = Counter("grpc_requests_total", "gRPC calls handled",
                        ["replica", "method", "code"], registry=REGISTRY)
GRPC_LATENCY = Histogram("grpc_request_duration_seconds", "gRPC call latency in seconds",
                         ["replica", "method"], buckets=BUCKETS, registry=REGISTRY)
GRPC_ACTIVE = Gauge("grpc_active_requests", "In-flight gRPC calls",
                    ["replica"], registry=REGISTRY)

HTTP_ROUTES = (("GET", "/api/attendance/<student_id>"), ("POST", "/api/attendance"))
GRPC_METHODS = ("GetAttendance", "MarkAttendance")


def prime_metrics():
    """Create the zero-valued series up front so an idle replica shows 0 (not 'no data')
    on the dashboard. Without this, replicas B and C would vanish from the A-only baseline."""
    r = REPLICA_ID
    HTTP_ACTIVE.labels(replica=r).set(0)
    GRPC_ACTIVE.labels(replica=r).set(0)
    for method, route in HTTP_ROUTES:
        HTTP_LATENCY.labels(replica=r, method=method, route=route)
        for status in ("200", "201", "400", "404", "409", "500"):
            HTTP_REQUESTS.labels(replica=r, method=method, route=route, status=status)
    for m in GRPC_METHODS:
        GRPC_LATENCY.labels(replica=r, method=m)
        for code in ("OK", "NOT_FOUND", "ALREADY_EXISTS", "INVALID_ARGUMENT", "UNKNOWN", "INTERNAL"):
            GRPC_REQUESTS.labels(replica=r, method=m, code=code)


prime_metrics()


# ----------------------------------------------------------------------------- logging
class JsonFormatter(logging.Formatter):
    def __init__(self, service):
        super().__init__()
        self.service = service

    def format(self, record):
        doc = {
            "@timestamp": datetime.fromtimestamp(record.created, timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "service": self.service,
            "replica": REPLICA_ID,
            "level": record.levelname,
            "message": record.getMessage(),
        }
        doc.update(getattr(record, "fields", {}) or {})
        return json.dumps(doc, separators=(",", ":"))


def get_logger(service):
    logger = logging.getLogger(service)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    fmt = JsonFormatter(service)
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    logger.addHandler(stream)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        fileh = logging.FileHandler(os.path.join(LOG_DIR, f"replica-{REPLICA_ID}-{service}.log"))
        fileh.setFormatter(fmt)
        logger.addHandler(fileh)
    except OSError:
        logger.warning("could not open log file in %s; logging to stdout only", LOG_DIR)
    return logger


def log_request(logger, **fields):
    logger.info("request completed", extra={"fields": fields})


# ----------------------------------------------------------------------------- delay
_delay = {"ts": 0.0, "ms": INJECT_DELAY_MS}


def current_delay_ms():
    now = time.monotonic()
    if now - _delay["ts"] >= 0.5:
        ms = INJECT_DELAY_MS
        try:
            with open(os.path.join(DATA_DIR, "control", f"delay_{REPLICA_ID}.ms")) as fh:
                ms = int(fh.read().strip() or 0)
        except (FileNotFoundError, ValueError, OSError):
            pass
        _delay.update(ts=now, ms=ms)
    return _delay["ms"]


def apply_delay():
    """Fixed artificial latency for the Part D least-request experiment.
    Applied inside business handlers only; health checks are never delayed."""
    ms = current_delay_ms()
    if ms > 0:
        time.sleep(ms / 1000.0)
