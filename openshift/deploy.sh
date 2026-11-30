#!/usr/bin/env bash
# Build CostGuard on OpenShift and apply the shared Kubernetes manifests. Untested on a live
# cluster; every step fails loudly. Replace k8s/base/secret.yaml placeholders before running.
set -euo pipefail

PROJECT="${OPENSHIFT_PROJECT:-costguard-devops}"
cd "$(dirname "$0")/.."

if grep -q "change-me" k8s/base/secret.yaml && [ "${ALLOW_PLACEHOLDER_SECRET:-0}" != "1" ]; then
  echo "k8s/base/secret.yaml still has placeholder credentials; edit it or set ALLOW_PLACEHOLDER_SECRET=1." >&2
  exit 1
fi

oc project "$PROJECT" >/dev/null 2>&1 || oc new-project "$PROJECT"

echo "[*] ImageStream and BuildConfig"
oc apply -n "$PROJECT" -f openshift/buildconfig.yaml

echo "[*] Building the image from the committed tree (git archive HEAD: no .env, .venv or .git)"
src=$(mktemp -d)
trap 'rm -rf "$src"' EXIT
git archive HEAD | tar -x -C "$src"
oc start-build costguard-build -n "$PROJECT" --from-dir="$src" --follow --wait

echo "[*] Application manifests"
oc apply -n "$PROJECT" -k k8s/base
oc apply -n "$PROJECT" -f openshift/route.yaml

echo "[*] Waiting for rollouts"
for deployment in postgres costguard-api costguard-runner otel-collector jaeger; do
  oc rollout status -n "$PROJECT" "deployment/$deployment" --timeout=300s
done

host=$(oc get route costguard-route -n "$PROJECT" -o jsonpath='{.spec.host}')
curl --fail --silent --show-error "https://$host/api/v1/ready" >/dev/null
echo "CostGuard is ready at https://$host"
