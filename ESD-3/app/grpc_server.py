"""gRPC server: unary AttendanceService + standard grpc.health.v1 health service
(used by Envoy's active gRPC health checks) + a tiny HTTP endpoint exposing Prometheus
metrics on :8001 (Prometheus scrapes the replica directly, never through Envoy)."""
import os
import time
import uuid
from concurrent import futures

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc
from prometheus_client import start_http_server

from . import attendance_pb2 as pb
from . import attendance_pb2_grpc as pb_grpc
from . import db, obs

log = obs.get_logger("attendance-grpc")
BIND_HOST = os.getenv("BIND_HOST", "0.0.0.0")
GRPC_PORT = int(os.getenv("GRPC_PORT", "50051"))
METRICS_PORT = int(os.getenv("GRPC_METRICS_PORT", "8001"))


class ObservabilityInterceptor(grpc.ServerInterceptor):
    """Per-call metrics, in-flight gauge, trace-ID propagation and JSON request log."""

    def intercept_service(self, continuation, details):
        handler = continuation(details)
        if handler is None or handler.request_streaming or handler.response_streaming:
            return handler
        if details.method.startswith("/grpc.health.v1.Health/"):
            return handler  # health checks are not application traffic
        method = details.method.rsplit("/", 1)[-1]
        md = dict(details.invocation_metadata or ())
        trace_id = md.get("x-trace-id") or md.get("x-request-id") or str(uuid.uuid4())
        inner = handler.unary_unary

        def wrapped(request, context):
            obs.GRPC_ACTIVE.labels(replica=obs.REPLICA_ID).inc()
            t0 = time.perf_counter()
            code = grpc.StatusCode.OK
            try:
                response = inner(request, context)
                code = context.code() or grpc.StatusCode.OK
                return response
            except Exception:
                code = context.code() or grpc.StatusCode.UNKNOWN
                raise
            finally:
                dur = time.perf_counter() - t0
                obs.GRPC_ACTIVE.labels(replica=obs.REPLICA_ID).dec()
                obs.GRPC_REQUESTS.labels(replica=obs.REPLICA_ID, method=method, code=code.name).inc()
                obs.GRPC_LATENCY.labels(replica=obs.REPLICA_ID, method=method).observe(dur)
                obs.log_request(log, protocol="gRPC", method="POST", path=details.method,
                                grpc_status=code.name, duration_ms=round(dur * 1000, 2),
                                trace_id=trace_id)

        return grpc.unary_unary_rpc_method_handler(
            wrapped,
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer)


class AttendanceService(pb_grpc.AttendanceServiceServicer):
    def GetAttendance(self, request, context):
        # Response header (not trailer) so Envoy can log %RESP(X-SERVED-BY)%.
        context.send_initial_metadata((("x-served-by", obs.REPLICA_ID),))
        obs.apply_delay()
        rows = db.get_attendance(request.student_id)
        if not rows:
            context.set_code(grpc.StatusCode.NOT_FOUND)
            context.set_details("student not found")
            return pb.GetAttendanceResponse(served_by=obs.REPLICA_ID)
        return pb.GetAttendanceResponse(
            records=[pb.AttendanceRecord(**r) for r in rows], served_by=obs.REPLICA_ID)

    def MarkAttendance(self, request, context):
        context.send_initial_metadata((("x-served-by", obs.REPLICA_ID),))
        obs.apply_delay()
        if not request.student_id or not request.class_date:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("student_id and class_date are required")
            return pb.MarkAttendanceResponse(created=False, served_by=obs.REPLICA_ID)
        created = db.mark_attendance(request.student_id, request.class_date, request.status or "present")
        if not created:
            context.set_code(grpc.StatusCode.ALREADY_EXISTS)
            context.set_details("duplicate attendance record")
        return pb.MarkAttendanceResponse(created=created, served_by=obs.REPLICA_ID)


def serve():
    db.init_db()
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=int(os.getenv("GRPC_WORKERS", "64"))),
        interceptors=[ObservabilityInterceptor()],
        options=[("grpc.max_concurrent_streams", 512)])
    pb_grpc.add_AttendanceServiceServicer_to_server(AttendanceService(), server)

    hs = health.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(hs, server)
    hs.set("", health_pb2.HealthCheckResponse.SERVING)
    hs.set("attendance.v1.AttendanceService", health_pb2.HealthCheckResponse.SERVING)

    server.add_insecure_port(f"{BIND_HOST}:{GRPC_PORT}")
    start_http_server(METRICS_PORT, addr=BIND_HOST, registry=obs.REGISTRY)
    server.start()
    log.info("gRPC server listening on %s:%s (replica %s)", BIND_HOST, GRPC_PORT, obs.REPLICA_ID)
    server.wait_for_termination()


if __name__ == "__main__":
    serve()
