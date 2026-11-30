#!/usr/bin/env bash
# Create (or reuse) a local kind cluster, build and load the CostGuard image, deploy
# k8s/overlays/kind, wait for every rollout, then smoke-test the deployment.
# Used locally and by CI (.github/workflows/deploy.yaml). Needs docker, kind and kubectl.
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER="${KIND_CLUSTER:-costguard}"
NS=costguard
IMAGE="${COSTGUARD_IMAGE:-costguard:latest}"

if ! kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  kind create cluster --name "$CLUSTER" --config k8s/overlays/kind/cluster.yaml --wait 120s
fi
kubectl config use-context "kind-$CLUSTER" >/dev/null

if [ "${SKIP_BUILD:-0}" != "1" ]; then
  docker build -t "$IMAGE" .
fi
kind load docker-image "$IMAGE" --name "$CLUSTER"

kubectl apply -k k8s/overlays/kind
for deployment in postgres jaeger otel-collector bifrost mock-provider costguard-api costguard-runner; do
  kubectl -n "$NS" rollout status "deployment/$deployment" --timeout=300s
done
# Pick up a rebuilt image with the same tag.
kubectl -n "$NS" rollout restart deployment/costguard-api deployment/costguard-runner deployment/mock-provider
for deployment in costguard-api costguard-runner mock-provider; do
  kubectl -n "$NS" rollout status "deployment/$deployment" --timeout=300s
done

exec scripts/kind-smoke.sh
