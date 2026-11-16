#!/bin/bash
# One container = one replica = HTTP (gunicorn :8000) + gRPC (:50051, metrics :8001).
# If either process dies the container exits, so `docker compose stop replica-b`
# and crashes always take down BOTH interfaces together.
set -u
BIND_HOST="${BIND_HOST:-0.0.0.0}"
HTTP_PORT="${HTTP_PORT:-8000}"

python -m app.grpc_server &
GRPC_PID=$!
gunicorn --workers 1 --threads "${HTTP_THREADS:-64}" --bind "${BIND_HOST}:${HTTP_PORT}" \
         --timeout 60 --access-logfile /dev/null --log-level warning app.http_app:app &
HTTP_PID=$!

trap 'kill -TERM $GRPC_PID $HTTP_PID 2>/dev/null' TERM INT
wait -n
STATUS=$?
kill -TERM $GRPC_PID $HTTP_PID 2>/dev/null
wait
exit $STATUS
