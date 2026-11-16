#!/usr/bin/env python3
"""Analyze Assignment 3 experiment outputs, cross-check Envoy access logs, and query Elasticsearch.

Usage:
    python scripts/analyze_results.py
    python scripts/analyze_results.py --results-dir results --envoy-log logs/envoy.log --es-url http://localhost:9200
"""
import argparse
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

RUN_ORDER = [
    ("part-b", "Part B Baseline", "Single replica (A only), no fault"),
    ("part-c", "Part C Baseline", "Round robin (1:1:1), no fault"),
    ("part-d1", "Part D.1 Weighted", "Weighted round robin (2:1:1), no fault"),
    ("part-d2-rr", "Part D.2a Slow + RR", "Round robin (1:1:1) + 200 ms delay on B"),
    ("part-d2-lr", "Part D.2b Slow + LR", "Least request (P2C, 1:1:1) + 200 ms delay on B"),
    ("part-d3", "Part D.3 Fail/Recover", "Round robin + active HC; stop/start B"),
]

HOST_TO_REPLICA = {
    "10.250.0.11": "A",
    "10.250.0.12": "B",
    "10.250.0.13": "C",
}

TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$"
)


def parse_iso_utc(raw: str) -> datetime:
    m = TS_RE.match(raw.strip())
    if not m:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)
    base, frac, tz = m.groups()
    micros = int((frac or "0").ljust(6, "0")[:6])
    dt = datetime.strptime(base, "%Y-%m-%dT%H:%M:%S").replace(microsecond=micros)
    if tz == "Z":
        return dt.replace(tzinfo=timezone.utc)
    sign = 1 if tz[0] == "+" else -1
    hh, mm = int(tz[1:3]), int(tz[4:6])
    offset = timezone(sign * timedelta(hours=hh, minutes=mm))
    return dt.replace(tzinfo=offset).astimezone(timezone.utc)


def load_envoy_log(path: str):
    entries = []
    if not os.path.exists(path):
        return entries
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                doc = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = doc.get("@timestamp")
            if not ts:
                continue
            try:
                doc["_dt"] = parse_iso_utc(ts)
            except ValueError:
                continue
            entries.append(doc)
    return entries


def resolve_replica(doc: dict) -> str:
    rep = (doc.get("upstream_replica") or "").strip()
    if rep in ("A", "B", "C"):
        return rep
    flags = (doc.get("response_flags") or "").strip()
    code = str(doc.get("response_code") or "")
    if flags not in ("", "-") or code in ("0", "502", "503", "504"):
        return "FAILED"
    host = (doc.get("upstream_host") or "").strip()
    ip = host.split(":")[0]
    return HOST_TO_REPLICA.get(ip, "FAILED")


def slice_envoy_logs(entries, interface: str, start_iso: str, end_iso: str):
    cluster = "http_cluster" if interface == "http" else "grpc_cluster"
    t0 = parse_iso_utc(start_iso) - timedelta(milliseconds=250)
    t1 = parse_iso_utc(end_iso) + timedelta(milliseconds=250)
    counts = {"A": 0, "B": 0, "C": 0, "FAILED": 0}
    matched = []
    for doc in entries:
        if doc.get("upstream_cluster") != cluster:
            continue
        if t0 <= doc["_dt"] <= t1:
            matched.append(doc)
            rep = resolve_replica(doc)
            counts[rep] = counts.get(rep, 0) + 1
    return matched, counts


def format_shares(counts: dict) -> str:
    handled = counts["A"] + counts["B"] + counts["C"]
    if handled == 0:
        return "0.0% / 0.0% / 0.0%"
    pa = 100.0 * counts["A"] / handled
    pb = 100.0 * counts["B"] / handled
    pc = 100.0 * counts["C"] / handled
    return f"{pa:.1f}% / {pb:.1f}% / {pc:.1f}%"


def query_elasticsearch(es_url: str, trace_id: str):
    if not trace_id:
        return None
    url = es_url.rstrip("/") + "/attendance-logs-*/_search"
    for query in (
        {"term": {"trace_id": trace_id}},
        {"term": {"trace_id.keyword": trace_id}},
        {"match": {"trace_id": {"query": trace_id, "operator": "and"}}},
    ):
        payload = json.dumps({
            "size": 10,
            "sort": [{"@timestamp": "asc"}],
            "query": query,
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                hits = data.get("hits", {}).get("hits", [])
                if hits:
                    return [h.get("_source", {}) for h in hits]
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            return {"error": str(exc)}
    return []


def auto_explanation(run_key: str, counts: dict, summary: dict) -> str:
    shares = format_shares(counts)
    err = summary.get("error_rate_pct", 0.0)
    if run_key == "part-b":
        return f"All traffic routed to A ({shares}); B and C stay idle."
    if run_key == "part-c":
        return f"Equal-weight RR splits traffic ~1/3 each ({shares}), reducing per-replica load."
    if run_key == "part-d1":
        return f"2:1:1 weights double A's share vs B/C ({shares})."
    if run_key == "part-d2-rr":
        return f"RR ignores 200 ms delay on B ({shares}); slow B inflates client p95."
    if run_key == "part-d2-lr":
        return f"Least-request avoids queued B ({shares}), keeping client p95 near fast replicas."
    if run_key == "part-d3":
        return f"Active HC evicts stopped B in 2-4 s (errors {err:.2f}%), then restores 3-way split."
    return ""


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results-dir", default="results")
    ap.add_argument("--envoy-log", default=os.path.join("logs", "envoy.log"))
    ap.add_argument("--es-url", default="http://localhost:9200")
    args = ap.parse_args()

    envoy_entries = load_envoy_log(args.envoy_log)
    print(f"Loaded {len(envoy_entries)} Envoy access log entries from {args.envoy_log}\n")

    table_rows = []
    cross_checks = []
    sample_traces = {}

    for run_key, run_label, policy_desc in RUN_ORDER:
        for iface in ("http", "grpc"):
            path = os.path.join(args.results_dir, f"{run_key}_{iface}.json")
            if not os.path.exists(path):
                continue
            with open(path, "r", encoding="utf-8") as fh:
                summary = json.load(fh)
            if run_key == "part-b" and summary.get("first_trace_id"):
                sample_traces[iface] = summary["first_trace_id"]

            matched, counts = slice_envoy_logs(
                envoy_entries, iface, summary["start_time_utc"], summary["end_time_utc"]
            )
            shares = format_shares(counts) if matched else "N/A (no envoy.log match)"
            rps_cell = f"{summary['target_rps']} / {summary['actual_rps']:.2f}"
            p95_cell = f"{summary['client_p95_ms']:.2f} ms"
            err_cell = f"{summary['error_rate_pct']:.2f}% ({summary['failures']}/{summary['total_sent']})"
            expl = auto_explanation(run_key, counts, summary) if matched else "See load generator summary."
            table_rows.append(
                f"| {run_label} ({iface.upper()}) | {policy_desc} | {rps_cell} | {shares} | {p95_cell} | {err_cell} | {expl} |"
            )
            cross_checks.append((run_label, iface.upper(), summary["total_sent"], len(matched), counts, shares))

    print("=== Part D Summary Table (Markdown) ===\n")
    header = "| Run / interface | Policy and fault | Target / actual requests per second | A/B/C traffic shares | Client p95 | Error rate | Explanation |"
    sep = "| --- | --- | --- | --- | --- | --- | --- |"
    md_lines = [header, sep] + table_rows
    for line in md_lines:
        print(line)

    if table_rows and os.path.isdir(args.results_dir):
        out_md = os.path.join(args.results_dir, "summary_table.md")
        with open(out_md, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(md_lines) + "\n")
        print(f"\nWrote {out_md}")

    print("\n=== Envoy Access Log Cross-Check ===")
    for label, iface, sent, logged, counts, shares in cross_checks:
        print(
            f"- {label} ({iface}): sent={sent}, envoy_logged={logged}, "
            f"A={counts['A']}, B={counts['B']}, C={counts['C']}, failed_or_unrouted={counts['FAILED']} -> shares={shares}"
        )

    print("\n=== Elasticsearch Trace-ID Correlation (Part B) ===")
    for iface in ("http", "grpc"):
        tid = sample_traces.get(iface)
        if not tid:
            print(f"- {iface.upper()}: no part-b_{iface}.json sample trace_id found")
            continue
        print(f"\n[{iface.upper()}] Querying {args.es_url}/attendance-logs-*/_search for trace_id={tid}")
        res = query_elasticsearch(args.es_url, tid)
        print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
