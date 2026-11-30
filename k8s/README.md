# Kubernetes

```
k8s/
  base/              app (2 replicas) + runner, Postgres 17 (PVC), OpenTelemetry Collector, Jaeger,
                     Service, nginx Ingress. No namespace; overlays set it.
  overlays/kind/     local cluster: namespace, demo mode (runs on the offline simulator)
  overlays/gke/      Google Kubernetes Engine: HTTPS load balancer on a static IP, sign-in required
```

**Status.** The kind overlay is deployed and smoke-tested by CI on every pull request
(`.github/workflows/deploy.yaml`) and by `scripts/kind-up.sh` locally. The base is what a real
cluster would run. The GKE overlay is deployed continuously from `main` by
`.github/workflows/cd.yaml`.

## Local cluster (kind)

Needs Docker, [kind](https://kind.sigs.k8s.io) and kubectl.

```bash
scripts/kind-up.sh      # create cluster "costguard", build + load the image, deploy, smoke-test
kubectl -n costguard port-forward svc/costguard-service 8000:80     # UI and API
kubectl -n costguard port-forward svc/jaeger 16686:16686            # traces
kind delete cluster --name costguard
```

The smoke test (`scripts/kind-smoke.sh`) checks readiness, runs the demo comparison through the
in-cluster runner on the offline simulator, expects the gate verdict `fail`, and confirms the app's traces
reached Jaeger through the Collector.

## Google Kubernetes Engine

Deployed by `scripts/gke-deploy.sh` (locally, or by `cd.yaml` on every push to `main`):

```bash
IMAGE=REGION-docker.pkg.dev/PROJECT/costguard/costguard:TAG scripts/gke-deploy.sh
```

On the first deploy it creates Secrets `costguard-db` (Postgres) and `costguard-auth` (sign-in)
with random passwords, and never replaces them. It applies the overlay with the image
substituted, waits for the rollouts, and smoke-tests the API, including that it refuses
unauthenticated requests.

**Public access.** The site is HTTPS only (plain HTTP redirects) with a Google-managed
certificate for `136-82-191-177.sslip.io`, a wildcard DNS name for the static IP; use your own
domain by pointing it at the IP and editing `overlays/gke/https.yaml`. Every page and API call
needs sign-in (`costguard/auth.py`): user `admin`, password from
`kubectl -n costguard get secret costguard-auth -o jsonpath='{.data.password}' | base64 -d`.
Browsers get a session cookie; scripts use Basic auth (`curl -u admin:PASSWORD`). Rotate the
password by editing the Secret and restarting `costguard-api` (this signs everyone out). Only
`/health` and `/api/v1/ready` are open, for the load balancer's health checks.

One-time setup, for reference (what the current deployment uses):
- a zonal Standard cluster with one `e2-standard-2` Spot node and Workload Identity
  (`--workload-pool=PROJECT.svc.id.goog`);
- an Artifact Registry Docker repository `costguard`;
- a global static IP: `gcloud compute addresses create costguard-ip --global`;
- the default network's `default-allow-ssh`, `-rdp` and `-icmp` firewall rules deleted (nothing
  needs them; the load balancer's health checks have their own GKE-managed rule);
- a billing budget with email alerts at 50%, 90% and 100%;
- for CD, a `github-deployer` service account (`roles/container.developer`, Artifact Registry
  writer on the repository) and a Workload Identity Federation provider that only accepts this
  repository's `main` branch. The workflow reads `GCP_PROJECT`, `GCP_REGION`, `GKE_CLUSTER`,
  `GKE_ZONE`, `WIF_PROVIDER` and `WIF_SERVICE_ACCOUNT` from repository variables. No keys are stored.

The GKE overlay has demo mode off: comparisons, gates, artifacts, the UI, API, CLI and traces
work. Models are reached on **Vertex AI without API keys**: experiments and
the investigator with provider `vertex` (for example `vertex/gemini-3.5-flash-lite` in Connections,
`examples/experiment_vertex.json` as a smoke test, or the 16-case `examples/support_suite/`) call Vertex directly from the runner. Keyed providers (Groq,
OpenRouter...) would need their key in a Secret referenced by the API and runner Deployments.

**Vertex AI setup (once per project).** The overlay creates Kubernetes service account `costguard`
(API and runner Deployments use it) annotated for Google service account
`costguard-app@PROJECT.iam.gserviceaccount.com`, and sets `VERTEX_PROJECT` / `VERTEX_LOCATION=global`
in the ConfigMap. `scripts/gke-deploy.sh` fills in `PROJECT` from `GCP_PROJECT`, else from the
`IMAGE` path, so the project id is not committed. What must exist outside the repository:
- the Vertex AI API enabled (`gcloud services enable aiplatform.googleapis.com`);
- the Google service account with `roles/aiplatform.user` on the project;
- Workload Identity on the cluster, and the binding
  `roles/iam.workloadIdentityUser` for `serviceAccount:PROJECT.svc.id.goog[costguard/costguard]`.

Prices are per call: put the model in the experiment's `pricing` (see `examples/pricing_vertex.json`,
Standard `global` list prices with their source). Regional locations list about 10% more, and some
models (`gemini-3.8-flash`) are served only in `global`. Thinking models bill reasoning as output:
give them room in `max_output_tokens`, or the answer is cut off while "thinking".
Jaeger is not exposed: `kubectl -n costguard port-forward svc/jaeger 16686:16686`.

## What runs where

| Piece | How |
| --- | --- |
| API (`costguard-api`) | 2 replicas. Init container runs `alembic upgrade head`; it waits for Postgres and takes an advisory lock, so replicas migrate one at a time. Readiness `/api/v1/ready` (503 while the database is down), liveness `/health`. Non-root, read-only capabilities dropped. |
| Runner (`costguard-runner`) | Polls the Postgres job queue; jobs are leased, never replayed after a lost lease. Logs `job_started` / `job_finished`. |
| Postgres | Single replica on a 5Gi PVC (`Recreate` strategy). |
| Tracing | The app pushes OTLP/HTTP to `otel-collector:4318` (batched, one exporter thread); the Collector forwards to Jaeger over OTLP/gRPC. Pipeline: `base/otel-collector-config.yaml` (also used by Docker Compose). Jaeger keeps traces in memory. |
| Model providers | Called directly by the API and runner (`costguard/providers.py`). GKE: `vertex` via Workload Identity. kind: the offline simulator. No gateway is deployed; `GATEWAY_URL` can point at any OpenAI-compatible endpoint. |

Secrets in `base/secret.yaml` are placeholders (`change-me`). Replace them for anything but a
throwaway cluster.

Not included yet: backups, an HPA (the in-process tracer is per pod), and a persistent trace
store.

