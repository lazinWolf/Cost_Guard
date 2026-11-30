#!/usr/bin/env bash
# Smoke-test a CostGuard deployment in the kind cluster through port-forwards:
# readiness, a demo comparison run by the in-cluster runner, the gate, and a trace in Jaeger.
set -euo pipefail
NS=costguard
API_PORT="${API_PORT:-18000}"
JAEGER_PORT="${JAEGER_PORT:-16686}"

kubectl -n "$NS" port-forward svc/costguard-service "$API_PORT:80" >/dev/null 2>&1 &
pf_api=$!
kubectl -n "$NS" port-forward svc/jaeger "$JAEGER_PORT:16686" >/dev/null 2>&1 &
pf_jaeger=$!
trap 'kill $pf_api $pf_jaeger 2>/dev/null || true' EXIT

api="http://127.0.0.1:$API_PORT"
for _ in $(seq 60); do curl -sf "$api/api/v1/ready" >/dev/null && break; sleep 1; done
curl -sf "$api/api/v1/ready" >/dev/null || { echo "FAIL: API not ready"; exit 1; }
echo "ok   readiness"

python3 - "$api" <<'PY'
import json, sys, time, urllib.request
api = sys.argv[1]
def call(path, body=None):
    req = urllib.request.Request(api + path, data=None if body is None else json.dumps(body).encode(),
                                 headers={"content-type": "application/json"}, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.load(res)
demo = call("/api/v1/demo", {})
jobs = [demo["baseline_job_id"], demo["candidate_job_id"]]
deadline = time.time() + 180
while time.time() < deadline:
    states = [call(f"/api/v1/jobs/{j}") for j in jobs]
    if all(s["state"] not in ("queued", "running") for s in states):
        break
    time.sleep(2)
else:
    sys.exit(f"FAIL: jobs did not finish: {[s['state'] for s in states]}")
if any(s["state"] != "completed" for s in states):
    sys.exit(f"FAIL: jobs ended {[(s['state'], s.get('error')) for s in states]}")
saved = call("/api/v1/comparisons", {"baseline_id": states[0]["artifact_id"], "candidate_id": states[1]["artifact_id"],
                                     "pricing": demo["pricing"], "policy": demo["policy"]})
status = saved.get("status") or saved.get("report", {}).get("status")
if status != "fail":
    sys.exit(f"FAIL: demo comparison status {status!r}, expected 'fail' (cost +57% vs a 10% limit)")
print(f"ok   demo jobs run by the in-cluster runner on the offline simulator; gate verdict: {status}")
PY

for _ in $(seq 30); do
  services=$(curl -sf "http://127.0.0.1:$JAEGER_PORT/api/services" || true)
  echo "$services" | grep -q '"costguard"' && break
  sleep 2
done
echo "$services" | grep -q '"costguard"' || { echo "FAIL: no costguard traces in Jaeger"; exit 1; }
traces=$(curl -sf "http://127.0.0.1:$JAEGER_PORT/api/traces?service=costguard&limit=20" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["data"]))')
echo "ok   $traces traces from service 'costguard' in Jaeger (app -> Collector -> Jaeger)"
echo "Smoke test passed."
