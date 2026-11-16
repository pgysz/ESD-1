"""HTTP API (Flask). Runs under gunicorn with ONE worker and many threads, so the
in-process Prometheus registry and the in-flight gauge are exact."""
import time
import uuid

from flask import Flask, Response, g, jsonify, request
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from . import db, obs

app = Flask(__name__)
log = obs.get_logger("attendance-http")
db.init_db()

UNINSTRUMENTED = {"/health", "/metrics"}  # health checks must not distort traffic shares


@app.before_request
def _start():
    if request.path in UNINSTRUMENTED:
        return
    g.t0 = time.perf_counter()
    # Same trace ID Envoy logged: x-trace-id (set by the client) or x-request-id (set by Envoy).
    g.trace_id = (request.headers.get("X-Trace-Id") or request.headers.get("X-Request-Id")
                  or str(uuid.uuid4()))
    g.active = True
    obs.HTTP_ACTIVE.labels(replica=obs.REPLICA_ID).inc()


@app.after_request
def _finish(resp):
    resp.headers["X-Served-By"] = obs.REPLICA_ID
    if getattr(g, "active", False):
        dur = time.perf_counter() - g.t0
        route = request.url_rule.rule if request.url_rule else "unmatched"
        obs.HTTP_REQUESTS.labels(replica=obs.REPLICA_ID, method=request.method,
                                 route=route, status=str(resp.status_code)).inc()
        obs.HTTP_LATENCY.labels(replica=obs.REPLICA_ID, method=request.method, route=route).observe(dur)
        resp.headers["X-Trace-Id"] = g.trace_id
        obs.log_request(log, protocol="HTTP/1.1", method=request.method, path=request.path,
                        response_code=resp.status_code, duration_ms=round(dur * 1000, 2),
                        trace_id=g.trace_id)
    return resp


@app.teardown_request
def _end(_exc):
    if getattr(g, "active", False):
        g.active = False
        obs.HTTP_ACTIVE.labels(replica=obs.REPLICA_ID).dec()


@app.get("/health")
def health():
    return jsonify(status="ok", replica=obs.REPLICA_ID)


@app.get("/metrics")
def metrics():
    return Response(generate_latest(obs.REGISTRY), mimetype=CONTENT_TYPE_LATEST)


@app.get("/api/attendance/<student_id>")
def get_attendance(student_id):
    obs.apply_delay()
    rows = db.get_attendance(student_id)
    if not rows:
        return jsonify(error="student not found", student_id=student_id, replica=obs.REPLICA_ID), 404
    return jsonify(student_id=student_id, count=len(rows), records=rows, replica=obs.REPLICA_ID)


@app.post("/api/attendance")
def mark_attendance():
    obs.apply_delay()
    body = request.get_json(silent=True) or {}
    sid, day, status = body.get("student_id"), body.get("class_date"), body.get("status", "present")
    if not sid or not day:
        return jsonify(error="student_id and class_date are required", replica=obs.REPLICA_ID), 400
    if db.mark_attendance(sid, day, status):
        return jsonify(created=True, replica=obs.REPLICA_ID), 201
    return jsonify(created=False, error="duplicate attendance record", replica=obs.REPLICA_ID), 409
