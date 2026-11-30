#!/usr/bin/env bash
# Deploy k8s/overlays/gke to the current kubectl context and smoke-test it.
#
#   IMAGE=asia-south1-docker.pkg.dev/PROJECT/costguard/costguard:TAG scripts/gke-deploy.sh
#
# The cluster needs a reserved global static IP named "costguard-ip" (see k8s/README.md).
# On the first deploy a random database password is generated into Secret costguard-db; later
# deploys keep it (Postgres only reads the password when it initialises its volume).
set -euo pipefail
cd "$(dirname "$0")/.."
: "${IMAGE:?set IMAGE to the full image reference, e.g. REGION-docker.pkg.dev/PROJECT/costguard/costguard:TAG}"
NS=costguard

kubectl apply -f k8s/overlays/gke/namespace.yaml
if ! kubectl -n "$NS" get secret costguard-db >/dev/null 2>&1; then
  password=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
  kubectl -n "$NS" create secret generic costguard-db \
    --from-literal=POSTGRES_PASSWORD="$password" \
    --from-literal=DATABASE_URL="postgresql+psycopg://costguard:${password}@postgres:5432/costguard"
  echo "created Secret costguard-db with a random password"
fi

# Every workload image is the placeholder costguard:latest in the base; point it at the registry.
kubectl kustomize k8s/overlays/gke | sed "s#image: costguard:latest#image: ${IMAGE}#" | kubectl apply -f -

for d in postgres jaeger otel-collector costguard-api costguard-runner; do
  kubectl -n "$NS" rollout status "deployment/$d" --timeout=600s
done

# In-cluster smoke test through a port-forward (independent of load balancer provisioning).
port="${API_PORT:-18000}"
kubectl -n "$NS" port-forward svc/costguard-service "$port:80" >/dev/null 2>&1 &
pf=$!
trap 'kill $pf 2>/dev/null || true' EXIT
api="http://127.0.0.1:$port"
for _ in $(seq 60); do curl -sf "$api/api/v1/ready" >/dev/null && break; sleep 1; done
curl -sf "$api/api/v1/ready" >/dev/null || { echo "FAIL: API not ready"; exit 1; }
echo "ok   readiness"
status=$(curl -sf -X POST "$api/compare" -H 'content-type: application/json' --data @examples/comparison.json \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["policy"]["status"])')
[ "$status" = fail ] || { echo "FAIL: examples/comparison.json gated '$status', expected 'fail'"; exit 1; }
echo "ok   POST /compare gates examples/comparison.json: $status"

ip=$(kubectl -n "$NS" get ingress costguard-ingress -o jsonpath='{.status.loadBalancer.ingress[0].ip}' || true)
echo "Deployed ${IMAGE}"
echo "Public URL: http://${ip:-<pending: the load balancer takes a few minutes>}/"
