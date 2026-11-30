#!/usr/bin/env bash
# Deploy k8s/overlays/gke to the current kubectl context and smoke-test it.
#
#   IMAGE=asia-south1-docker.pkg.dev/PROJECT/costguard/costguard:TAG scripts/gke-deploy.sh
#
# The cluster needs a reserved global static IP named "costguard-ip" (see k8s/README.md).
# Vertex AI needs no key, but the Workload Identity setup in k8s/README.md must exist first.
# GCP_PROJECT (optional) overrides the project taken from IMAGE for Vertex and Workload Identity.
# On the first deploy random passwords are generated into Secrets costguard-db (Postgres) and
# costguard-auth (the "admin" sign-in); later deploys keep both. Read the sign-in password with:
#   kubectl -n costguard get secret costguard-auth -o jsonpath='{.data.password}' | base64 -d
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
if ! kubectl -n "$NS" get secret costguard-auth >/dev/null 2>&1; then
  kubectl -n "$NS" create secret generic costguard-auth \
    --from-literal=password="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
  echo "created Secret costguard-auth (sign in as admin; password in the Secret)"
fi

# The overlay keeps the Google Cloud project id out of git as the placeholder PROJECT_ID (Workload
# Identity annotation, VERTEX_PROJECT). Take it from GCP_PROJECT, else from the image path
# REGION-docker.pkg.dev/PROJECT/REPO/NAME:TAG.
PROJECT="${GCP_PROJECT:-$(printf '%s' "$IMAGE" | cut -d/ -f2)}"
[[ "$PROJECT" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || { echo "FAIL: cannot determine the project id; set GCP_PROJECT"; exit 1; }

# Every workload image is the placeholder costguard:latest in the base; point it at the registry.
kubectl kustomize k8s/overlays/gke | sed -e "s#image: costguard:latest#image: ${IMAGE}#" -e "s#PROJECT_ID#${PROJECT}#g" | kubectl apply -f -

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
code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$api/compare" -H 'content-type: application/json' -d '{}')
[ "$code" = 401 ] || { echo "FAIL: unauthenticated request got $code, expected 401"; exit 1; }
echo "ok   unauthenticated API request refused (401)"
password=$(kubectl -n "$NS" get secret costguard-auth -o jsonpath='{.data.password}' | base64 -d)
# Credentials go through stdin (-K -), not the command line where other processes could see them.
status=$(printf 'user = "admin:%s"\n' "$password" | curl -sf -K - -X POST "$api/compare" -H 'content-type: application/json' --data @examples/comparison.json \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["policy"]["status"])')
[ "$status" = fail ] || { echo "FAIL: examples/comparison.json gated '$status', expected 'fail'"; exit 1; }
echo "ok   POST /compare gates examples/comparison.json: $status"

host=$(kubectl -n "$NS" get managedcertificate costguard-cert -o jsonpath='{.spec.domains[0]}')
cert=$(kubectl -n "$NS" get managedcertificate costguard-cert -o jsonpath='{.status.certificateStatus}' || true)
echo "Deployed ${IMAGE}"
echo "Certificate: ${cert:-Provisioning}"
echo "Public URL: https://${host}/"
