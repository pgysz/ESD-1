#!/usr/bin/env bash
# Applies the ILM policy (delete logs after 3 days), the attendance-logs-* index
# template, and creates the Kibana Data View so Discover works immediately.
#
# Usage: ./observability/elasticsearch/setup-ilm.sh

set -e

ES_HOST="${ES_HOST:-http://localhost:9200}"
KIBANA_HOST="${KIBANA_HOST:-http://localhost:5601}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "Applying ILM policy 'attendance-logs-policy' (delete after 3 days)..."
curl -s -X PUT "$ES_HOST/_ilm/policy/attendance-logs-policy" \
  -H "Content-Type: application/json" \
  -d @"$SCRIPT_DIR/ilm-policy.json"
echo

echo "Applying index template binding attendance-logs-* to that policy..."
curl -s -X PUT "$ES_HOST/_index_template/attendance-logs-template" \
  -H "Content-Type: application/json" \
  -d @"$SCRIPT_DIR/index-template.json"
echo

echo "Creating Kibana Data View 'attendance-logs-*' (best-effort if Kibana is ready)..."
curl -s -X POST "$KIBANA_HOST/api/data_views/data_view" \
  -H "kbn-xsrf: true" \
  -H "Content-Type: application/json" \
  -d '{"data_view":{"title":"attendance-logs-*","name":"attendance-logs-*","timeFieldName":"@timestamp"}}' || true
echo
echo "Done. Open Kibana Discover at $KIBANA_HOST and filter with: trace_id : \"<TRACE_ID>\""
