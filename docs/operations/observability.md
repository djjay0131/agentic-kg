---
title: API latency & health dashboard
nav_order: 16
---

# API latency & health dashboard

Staging used to feel slow on the first visit after idle because both Cloud Run
services were scaled to zero: the browser started the UI container, then the API
container, and the API lifespan connected to Neo4j and reconciled stale runs
before it served anything (observed as 15-25 s of "Loading..."). The fix has
three parts, all in this repository:

1. **Keep staging warm.** `infra/envs/staging.tfvars` sets
   `api_min_instances = 1` and `ui_min_instances = 1`. `cpu_idle = true` keeps
   the idle instance on the cheaper throttled rate, and `startup_cpu_boost` is
   on so a cold revision still starts quickly when the platform does add one.
2. **Make cold start cheap anyway.** The API lifespan now schedules the workflow
   runner build and `reconcile_stale_runs` in the background; `/health` is a
   lightweight liveness probe that never touches Neo4j, and `/ready` is the
   separate deep check. Heavy imports (the LLM SDK path, the extraction
   pipeline, the review queue / matching agents) are deferred until a request
   needs them.
3. **Measure it.** `deploy-master` runs `agentic-kg latency-check` inside the
   staging ingest Job after every deploy. It reports cold-start TTFB and the
   median/p95 of ~20 warm requests to the main read endpoints, prints a table to
   the job summary, and fails the deploy only when warm p95 exceeds the
   threshold.

## The dashboard

Terraform owns the dashboard (`google_monitoring_dashboard.api_latency`) and the
log-based distribution metric (`google_logging_metric.api_request_latency`).
After an apply, get the console link with:

```bash
cd infra
terraform init -backend-config="prefix=agentic-kg/staging"
terraform output -raw latency_dashboard_url
```

The dashboard shows:

| Panel | Source |
|---|---|
| Request latency **p50** by route | log-based metric `agentic_kg_api_request_latency_<env>`, `jsonPayload.duration_ms`, grouped by `jsonPayload.route` |
| Request latency **p95** by route | same metric, `ALIGN_PERCENTILE_95` |
| Instance count (warm instances) | `run.googleapis.com/container/instance_count` |
| Container startup latency p50 | `run.googleapis.com/container/startup_latencies` |
| 5xx rate | `run.googleapis.com/request_count`, `response_code_class=5xx` |

All dashboards in the project:
<https://console.cloud.google.com/monitoring/dashboards?project=vt-gcp-00042>.

## The request log the metric reads

The API request middleware writes one JSON line per request to stdout, so Cloud
Logging stores it as `jsonPayload` regardless of the app's `LOG_FORMAT`:

```json
{"event":"http_request","route":"/api/problems","method":"GET","status":200,
 "duration_ms":42.3,"cold_start":false,"request_id":"a1b2c3"}
```

`cold_start=true` marks the first **non-probe** request an instance serves, so a
cold start is distinguishable from steady state. `/health` and `/ready` are
probes and do not consume the flag.

## The latency check

`agentic-kg latency-check` runs on the `job` image. It is normally started by
`deploy-master` through the ingest Job (the API is private per ADR-0012, and the
Job identity already has `roles/run.invoker`):

```bash
gcloud run jobs execute agentic-kg-ingest-staging \
  --args=latency-check,--url=https://agentic-kg-api-staging-....run.app,--threshold-ms=2000,--requests=20,--markdown \
  --region=us-central1 --wait
```

- **Cold-start TTFB** is the first `/health` request. It is reported on the job
  summary and **never gates**.
- **Warm p95** per endpoint and overall gates the deploy. The default is
  `2000 ms`; override it with the repository variable
  `STAGING_LATENCY_P95_THRESHOLD_MS` (and `STAGING_LATENCY_REQUESTS` for the
  sample size). The generous threshold exists to catch a real regression such as
  the "15-25 s workflow list" without flaking on normal jitter.
- The probe waits for `/ready` before measuring, so a still-initialising
  instance is not mistaken for a warm one.

## Why the UI TTFB is measured elsewhere

The UI is behind IAP (ADR-0012). A Cloud Run Job service account is not an IAP
end user, so the Job probe cannot call the UI. Instead the `post-deploy-ui-tests`
job, which mints an authorized IAP JWT for the `agentic-kg-e2e-<env>` account,
measures the UI's time-to-first-byte with `curl` and puts it on the job summary.
Warm API read latency is always measured directly against the API by the Job
probe.
