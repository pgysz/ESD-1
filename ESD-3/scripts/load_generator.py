#!/usr/bin/env python3
"""Open-loop, fixed-rate load generator for HTTP and gRPC (A3 Part B).

    python scripts/load_generator.py --interface http --rps 50 --duration 60
    python scripts/load_generator.py --interface grpc --rps 50 --duration 60 --output-json run.json

Strict open-loop pacing: request i is DISPATCHED at start + i/RPS seconds on an absolute
schedule. A slow or failed response never delays the next dispatch (no waiting, no
back-pressure, no catch-up throttling), so latency/queueing is visible in the results
instead of being hidden by the client.

No retries and no client-side circuit breaking: aiohttp does not retry; the gRPC channel
sets grpc.enable_retries=0. Every call carries a fresh UUID x-trace-id (HTTP header /
gRPC metadata) that Envoy and the replicas both log.

gRPC uses ONE persistent channel (one TCP connection to Envoy). Calls are made with the
generic API and a hand-encoded protobuf request, so the client needs only `grpcio` and
`aiohttp` - no generated stubs or protobuf package.
"""
import argparse
import asyncio
import json
import statistics
import sys
import time
import uuid
from datetime import datetime, timezone


def utc_iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def pct(sorted_vals, q):
    if not sorted_vals:
        return float("nan")
    idx = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


def encode_string_field1(value: str) -> bytes:
    """protobuf wire format for `message M { string field1 = 1; }`: tag 0x0A, varint length, bytes."""
    raw = value.encode()
    n, out = len(raw), bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            break
    return b"\x0a" + bytes(out) + raw


class Stats:
    def __init__(self):
        self.sent = 0
        self.ok = 0
        self.fail = 0
        self.latencies_ms = []
        self.outcomes = {}        # status code / error name -> count
        self.timeline = {}        # second since start -> [sent, ok, fail]
        self.first_trace = None
        self.last_trace = None

    def record(self, second, ok, latency_ms, outcome):
        self.latencies_ms.append(latency_ms)
        self.outcomes[outcome] = self.outcomes.get(outcome, 0) + 1
        slot = self.timeline.setdefault(second, [0, 0, 0])
        slot[1 if ok else 2] += 1
        if ok:
            self.ok += 1
        else:
            self.fail += 1


async def run_http(args, stats, t_start):
    import aiohttp
    url = args.target.rstrip("/") + args.path
    connector = aiohttp.TCPConnector(limit=0)  # unlimited concurrency: never throttle the schedule
    timeout = aiohttp.ClientTimeout(total=args.timeout)
    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        async def one(second):
            trace = str(uuid.uuid4())
            stats.first_trace = stats.first_trace or trace
            stats.last_trace = trace
            t0 = time.perf_counter()
            try:
                async with session.get(url, headers={"x-trace-id": trace}) as resp:
                    await resp.read()
                    ok, outcome = 200 <= resp.status < 300, str(resp.status)
            except asyncio.TimeoutError:
                ok, outcome = False, "timeout"
            except Exception as exc:  # connection refused/reset etc. - counted, never retried
                ok, outcome = False, type(exc).__name__
            stats.record(second, ok, (time.perf_counter() - t0) * 1000, outcome)
        await schedule(args, stats, t_start, one)


async def run_grpc(args, stats, t_start):
    import grpc
    options = [("grpc.enable_retries", 0), ("grpc.max_concurrent_streams", 1000)]
    async with grpc.aio.insecure_channel(args.target, options=options) as channel:
        call = channel.unary_unary(args.grpc_method,
                                   request_serializer=lambda b: b,
                                   response_deserializer=lambda b: b)
        payload = encode_string_field1(args.student)

        async def one(second):
            trace = str(uuid.uuid4())
            stats.first_trace = stats.first_trace or trace
            stats.last_trace = trace
            t0 = time.perf_counter()
            try:
                await call(payload, metadata=(("x-trace-id", trace),), timeout=args.timeout)
                ok, outcome = True, "OK"
            except grpc.aio.AioRpcError as exc:
                ok, outcome = False, exc.code().name
            except Exception as exc:
                ok, outcome = False, type(exc).__name__
            stats.record(second, ok, (time.perf_counter() - t0) * 1000, outcome)
        await channel.channel_ready()  # open the single connection before the clock starts
        t_start[0] = time.time()
        await schedule(args, stats, t_start, one)


async def schedule(args, stats, t_start, one):
    """Dispatch on an absolute schedule: request i at t0 + i/rps. Never waits for a response."""
    total = int(round(args.rps * args.duration))
    interval = 1.0 / args.rps
    loop = asyncio.get_running_loop()
    base = loop.time() + 0.05
    t_start[0] = time.time() + 0.05
    tasks = []
    for i in range(total):
        delay = base + i * interval - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)
        second = int(i * interval)
        stats.sent += 1
        stats.timeline.setdefault(second, [0, 0, 0])[0] += 1
        tasks.append(asyncio.create_task(one(second)))
    t_start[1] = time.time()  # time the last request was dispatched
    if tasks:
        await asyncio.wait(tasks, timeout=args.timeout + 2)  # let stragglers finish or time out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--interface", choices=["http", "grpc"], required=True)
    ap.add_argument("--rps", type=int, required=True, help="target requests per second")
    ap.add_argument("--duration", type=int, required=True, help="seconds of load")
    ap.add_argument("--target", help="default: http://localhost:8080 (http) or localhost:9090 (grpc)")
    ap.add_argument("--path", default="/api/attendance/S001", help="HTTP read-only operation")
    ap.add_argument("--student", default="S001", help="student_id for the gRPC GetAttendance call")
    ap.add_argument("--grpc-method", default="/attendance.v1.AttendanceService/GetAttendance")
    ap.add_argument("--timeout", type=float, default=5.0, help="per-request timeout in seconds")
    ap.add_argument("--output-json", help="also write the summary (with per-second timeline) here")
    args = ap.parse_args()
    if args.rps <= 0 or args.duration <= 0:
        ap.error("--rps and --duration must be positive")
    args.target = args.target or ("http://localhost:8080" if args.interface == "http" else "localhost:9090")

    stats, t_start = Stats(), [time.time(), time.time()]
    try:
        asyncio.run((run_http if args.interface == "http" else run_grpc)(args, stats, t_start))
    except KeyboardInterrupt:
        print("interrupted - reporting what was sent so far", file=sys.stderr)
    t_end = time.time()

    lat = sorted(stats.latencies_ms)
    dispatch_span = max(t_start[1] - t_start[0], 1e-9)
    actual_rps = stats.sent / dispatch_span if stats.sent > 1 else 0.0
    done = stats.ok + stats.fail
    summary = {
        "interface": args.interface,
        "target": args.target + (args.path if args.interface == "http" else args.grpc_method),
        "duration_s": args.duration,
        "target_rps": args.rps,
        "actual_rps": round(actual_rps, 2),
        "total_sent": stats.sent,
        "successes": stats.ok,
        "failures": stats.fail + max(0, stats.sent - done),  # unfinished calls count as failures
        "error_rate_pct": round(100.0 * (stats.fail + max(0, stats.sent - done)) / stats.sent, 2) if stats.sent else 0.0,
        "client_p50_ms": round(pct(lat, 0.50), 2),
        "client_p95_ms": round(pct(lat, 0.95), 2),
        "client_p99_ms": round(pct(lat, 0.99), 2),
        "client_mean_ms": round(statistics.fmean(lat), 2) if lat else None,
        "outcomes": stats.outcomes,
        "start_time_utc": utc_iso(t_start[0]),
        "end_time_utc": utc_iso(t_end),
        "first_trace_id": stats.first_trace,
        "last_trace_id": stats.last_trace,
    }

    print("=== Load generator summary ===")
    print(f"Interface        : {summary['interface']}")
    print(f"Target           : {summary['target']}")
    print(f"Duration (s)     : {summary['duration_s']}")
    print(f"Target RPS       : {summary['target_rps']}")
    print(f"Actual RPS       : {summary['actual_rps']}")
    print(f"Total sent       : {summary['total_sent']}")
    print(f"Successes        : {summary['successes']}")
    print(f"Failures         : {summary['failures']}")
    print(f"Error rate (%)   : {summary['error_rate_pct']:.2f}")
    print(f"Client p95 (ms)  : {summary['client_p95_ms']}")
    print(f"(p50 {summary['client_p50_ms']} ms | p99 {summary['client_p99_ms']} ms)")
    print(f"Outcomes         : {json.dumps(stats.outcomes, sort_keys=True)}")
    print(f"Window (UTC)     : {summary['start_time_utc']} -> {summary['end_time_utc']}")
    print(f"Sample trace_id  : {summary['first_trace_id']}")

    if args.output_json:
        summary["timeline"] = {str(s): {"sent": v[0], "ok": v[1], "fail": v[2]}
                               for s, v in sorted(stats.timeline.items())}
        with open(args.output_json, "w") as fh:
            json.dump(summary, fh, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
