# Single image for all three replicas; REPLICA_ID (and friends) set per-service in
# docker-compose.yml. Runs both HTTP (gunicorn) and gRPC servers via start.sh.
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ app/
COPY start.sh .
RUN chmod +x start.sh

ENV PYTHONUNBUFFERED=1 \
    BIND_HOST=0.0.0.0 \
    HTTP_PORT=8000 \
    GRPC_PORT=50051 \
    GRPC_METRICS_PORT=8001 \
    DATA_DIR=/data \
    LOG_DIR=/logs \
    REPLICA_ID=A \
    INJECT_DELAY_MS=0

EXPOSE 8000 50051 8001

HEALTHCHECK --interval=5s --timeout=2s --start-period=5s --retries=3 \
  CMD curl -fs http://localhost:8000/health || exit 1

CMD ["./start.sh"]
