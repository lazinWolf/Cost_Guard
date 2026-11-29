# Kubernetes and OpenShift manifests

**Status: untested on a live cluster.** CI (`.github/workflows/manifests.yaml`) validates these
files against the Kubernetes schemas and builds the image; nothing is deployed automatically.
The tested deployment path is Docker Compose (`compose.yaml`).

What is here:

| File | Contents |
| --- | --- |
| `secret.yaml` | DB password and `DATABASE_URL` (**placeholders: replace before deploying**) |
| `configmap.yaml` | OTLP endpoint, gateway URL, demo flag |
| `postgres.yaml` | Postgres 16 with a 5Gi PVC |
| `deployment.yaml` | API (runs `alembic upgrade head` in an init container, readiness on `/api/v1/ready`) and the job runner |
| `service.yaml`, `ingress.yaml` | ClusterIP service and an nginx Ingress for `costguard.local` |
| `otel-collector.yaml` | OpenTelemetry Collector receiving the app's OTLP/HTTP traces |

Not included: the model gateway (Bifrost or any OpenAI-compatible endpoint at `GATEWAY_URL`),
TLS for the Ingress, backups, and an HPA (the tracer is in-memory per pod).

## Kubernetes

Build and push the image from the repository's `Dockerfile`, set it in `deployment.yaml`
(or `kind load docker-image costguard:latest` for a local kind cluster), then:

```bash
kubectl apply -f k8s/namespace.yaml
kubectl apply -k k8s -n costguard
kubectl rollout status -n costguard deployment/costguard-api
```

## OpenShift

`openshift/deploy.sh` creates the project, builds the image with the BuildConfig, applies these
manifests and the Route, waits for the rollouts and checks `/api/v1/ready`.
