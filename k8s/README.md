# Kubernetes and OpenShift

```
k8s/
  base/              app (2 replicas) + runner, Postgres 17 (PVC), OpenTelemetry Collector, Jaeger,
                     Service, nginx Ingress. No namespace; overlays set it.
  overlays/kind/     local cluster: namespace, demo mode, Bifrost gateway + mock provider
openshift/           ImageStream + binary BuildConfig, Route, deploy.sh
```

**Status.** The kind overlay is deployed and smoke-tested by CI on every pull request
(`.github/workflows/deploy.yaml`) and by `scripts/kind-up.sh` locally. The base is what a real
cluster would run. The OpenShift files are schema-checked but have not been run on a cluster.

## Local cluster (kind)

Needs Docker, [kind](https://kind.sigs.k8s.io) and kubectl.

```bash
scripts/kind-up.sh      # create cluster "costguard", build + load the image, deploy, smoke-test
kubectl -n costguard port-forward svc/costguard-service 8000:80     # UI and API
kubectl -n costguard port-forward svc/jaeger 16686:16686            # traces
kind delete cluster --name costguard
```

The smoke test (`scripts/kind-smoke.sh`) checks readiness, runs the demo comparison through the
in-cluster runner and Bifrost, expects the gate verdict `fail`, and confirms the app's traces
reached Jaeger through the Collector.

## What runs where

| Piece | How |
| --- | --- |
| API (`costguard-api`) | 2 replicas. Init container runs `alembic upgrade head`; it waits for Postgres and takes an advisory lock, so replicas migrate one at a time. Readiness `/api/v1/ready` (503 while the database is down), liveness `/health`. Non-root, read-only capabilities dropped. |
| Runner (`costguard-runner`) | Polls the Postgres job queue; jobs are leased, never replayed after a lost lease. Logs `job_started` / `job_finished`. |
| Postgres | Single replica on a 5Gi PVC (`Recreate` strategy). |
| Tracing | The app pushes OTLP/HTTP to `otel-collector:4318` (batched, one exporter thread); the Collector forwards to Jaeger over OTLP/gRPC. Pipeline: `base/otel-collector-config.yaml` (also used by Docker Compose). Jaeger keeps traces in memory. |
| Model gateway | `GATEWAY_URL` (default `http://bifrost:8080`). Only the kind overlay deploys Bifrost, with the mock provider. |

Secrets in `base/secret.yaml` are placeholders (`change-me`). Replace them for anything but a
throwaway cluster.

Not included yet: TLS, backups, an HPA (the in-process tracer is per pod), and a persistent trace
store.

## OpenShift

`openshift/deploy.sh` creates the project, uploads the committed tree (`git archive HEAD`) to the
binary BuildConfig, applies `k8s/base` and the Route, waits for the rollouts and checks
`/api/v1/ready`.
