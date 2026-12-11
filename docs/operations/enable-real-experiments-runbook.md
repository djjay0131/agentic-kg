---
title: Enable real experiments on staging
nav_exclude: true
---

# Enable real experiments on staging

This is the operator procedure for turning on the real experiment tiers
(ADR-0014). The tiers are **Tier 0** (offline simulation, the unchanged
default), **Tier 1** (brokered real chat/embedding models) and **Tier 2**
(Tier 1 plus curated read-only datasets).

The scaffolding PR ships both tiers **disabled**. Real experiments are enabled
by a human in one reviewed `terraform apply`; the evaluation gates still let a
human choose the tier and USD cap per proposal, so an enabled tier is available,
not forced. The design and the network path are in
[ADR-0014](https://github.com/djjay0131/agentic-kg/blob/master/llm/governance/adr/0014-real-experiment-tiers.md).

> Nothing in this runbook reads, prints or stores a secret value. The signing
> key is generated inside GCP by the rotation Job (ADR-0007); the provider keys
> are already in Secret Manager.

## What enabling creates

| Flag (in `infra/envs/staging.tfvars`) | Creates |
|---|---|
| `experiment_tier1_enabled = true` | the internal broker Cloud Run service, its identity, scoped secret/network grants, the experiment-SA and worker `run.invoker` grants, the signing-secret container and rotation Job, the private `*.<region>.run.app` DNS zone in the experiment VPC, and a small worker egress subnet + private `broker-hostname` → Private Google Access zone in the application VPC (where the ingest Job runs the deploy probe and reads usage) |
| `experiment_tier2_enabled = true` | the curated-datasets bucket wiring and the read-only dataset grant (requires Tier 1) |

## Order (do not reorder)

1. **Set the flag(s) and apply once.**

   ```hcl
   experiment_tier1_enabled = true
   # Tier 2 (also set these, or the Tier 2 probe reports skipped):
   experiment_tier2_enabled = true
   experiment_datasets_bucket = "vt-gcp-00042-agentic-kg-datasets-staging"
   experiment_job_timeout     = 1200   # Tier 2 needs >= experiment_tier2_timeout_seconds
   ```

   `experiment_datasets_bucket` is what creates the curated-datasets bucket and
   its prefix-scoped read grant; with only the flag set and no bucket (and no
   `EXPERIMENT_DATASETS_DIR` on the worker) the Tier 2 probe reports `skipped`.

   Run the reviewed Terraform apply. The plan must show **add/change only,
   0 destroy**; the broker, its identity, its grants, the worker egress subnet,
   the DNS zones and the datasets bucket are new resources (the existing
   open-sign-in IAM flip from #184 may still be in the plan). Staging stays on
   Tier 0 until the checks below pass.

   The broker is internal-only, and both callers must reach it over Private
   Google Access: the sandbox from the experiment VPC, and the worker/ingest
   Job (which mints the token, reads usage and runs `sandbox-check`) from the
   application VPC. The shared `default` subnet has Private Google Access off,
   so the apply creates a small dedicated egress subnet
   (`worker_egress_subnet_cidr`, default `10.61.0.0/24`, PGA on) and runs the
   ingest Job there when Tier 1 is on. Its CIDR is added to the Neo4j ingress
   allow so the Job keeps its database path; with Tier 1 off nothing changes.

2. **Run the rotation workflow** so a real signing key exists. The broker
   refuses the public placeholder seed, so Tier 1 is unavailable until this
   step.

   ```bash
   gh workflow run rotate-experiment-broker-token.yml -f reason="enable Tier 1"
   ```

   This generates the key inside GCP, installs it, rolls the API, the ingest
   Job and the broker so they read the new version, sets the `previous` alias
   (so in-flight tokens survive a rotation for their short TTL) and disables
   versions older than the previous.

3. **Run `sandbox-check` and read both tier probe verdicts.** It runs in the
   same ingest Job, service account and network a real workflow step uses.
   `deploy-master.yml` is push-triggered (it has no `workflow_dispatch`), so a
   normal push to master runs the check; re-run it directly in the ingest Job on
   demand:

   ```bash
   gcloud run jobs execute agentic-kg-ingest-staging \
     --region us-central1 --project vt-gcp-00042 --wait \
     --args=sandbox-check,--backend=cloudrun_job,--bucket=vt-gcp-00042-agentic-kg-experiments,--prefix=staging,--job=agentic-kg-experiment-staging,--project=vt-gcp-00042,--region=us-central1
   # the execution logs end with one line:
   #   SANDBOX_CHECK_VERDICT {"ok": true, ..., "tiers": {
   #     "tier1": {"ok": true, "category": "ok", ...},
   #     "tier2": {"ok": true, "category": "ok", ...}}}
   ```

   A merge to master that touches `packages/**` triggers `deploy-master` (and
   therefore `sandbox-check`). If that deploy runs before the apply and rotation
   are done, it reports Tier 1/2 as `skipped`, which is expected; re-run the
   check after the apply and rotation to see `ok`.

   - Tier 1 `ok` means the broker answered a chat call and an embedding call and
     **rejected an over-cap call with 429**.
   - Tier 2 `ok` means a curated fixture loaded.
   - `skipped` means the tier's infrastructure is not present. Do **not** treat a
     skipped probe as green.

4. **Enable the tiers for proposals.** With the probes green, `approve_proposal`
   offers the tier and an editable USD cap; the human selects Tier 1 or Tier 2
   and the budget. To make a real tier the default for unattended cycles, set
   `EXPERIMENT_DEFAULT_TIER` on the worker (Terraform variable
   `experiment_default_tier`, default `0`).

## Rollback

Set `experiment_tier1_enabled = false` (and Tier 2) and apply. The broker
service and its DNS zone are removed; the API and worker keep no broker env, and
an evaluation that requests a real tier degrades to Tier 0 with the reason
recorded. Keep `experiment_broker_token` and its versions: re-enabling reuses
them, and rotating is cheaper than re-seeding.

## Default caps

Per-run, enforced by the broker against a durable ledger:

| Cap | Default | Override (Terraform) |
|---|---|---|
| requests | 40 | `experiment_cap_max_requests` |
| input tokens | 60,000 | `experiment_cap_max_input_tokens` |
| output tokens | 20,000 | `experiment_cap_max_output_tokens` |
| USD | $0.50 per run | `experiment_cap_max_usd` (a human may lower it at the gate) |
| wall clock | 900 s | `experiment_cap_wall_clock_seconds` |

Server-side maxima (`EXPERIMENT_SERVER_MAX_*`) bound a compromised worker; they
are not meant to be raised casually. Brokered spend is also added to the cycle's
per-cycle USD cap, so a cycle stops with `stopped_by_budget` when the budget is
exhausted.

## Monthly cost drivers

There is no fixed monthly platform fee. The cost drivers are:

- **Provider tokens.** This is the dominant cost. A single Tier 1 run is a few
  cents at the default caps; the USD cap is the hard bound, not a forecast.
  Prices come from `config/experiment_model_prices.json` (USD per 1M tokens,
  reviewed with the model allow-list; unknown models are refused).
- **Broker Cloud Run.** Scales to zero (`min_instance_count = 0`), so idle cost
  is ~0. It runs only during a brokered call; set
  `experiment_broker_max_instances` (default 3) to bound concurrency.
- **Experiment Cloud Run Job.** One short execution per Tier 1 run, bounded by
  `experiment_job_timeout` (Tier 2 needs it >= 1200 s).
- **Neo4j ledger.** One small node per run in the application namespace; no new
  infrastructure.
- **GCS.** Script inputs/outputs (30-day lifecycle) and, for Tier 2, the
  read-only dataset objects.

The price table is an estimate, not a bill. Re-check the provider pricing pages
when the model allow-list changes.

## Troubleshooting

| Symptom | Check |
|---|---|
| `sandbox-check` says Tier 1 `skipped` | `experiment_tier1_enabled` applied, and the rotation workflow ran (the placeholder seed is refused) |
| Tier 1 probe fails `connectivity` from the Job | the private `*.<region>.run.app` zone exists in the experiment VPC and the Private Google Access allow is present |
| Tier 1 probe returns `404` with an **HTML** body (`Error: Page not found`) | the request reached the Google Frontend, not a container: the internal-only broker was called from a network without the Private Google Access path. The probe (and the worker) run in the ingest Job on the application VPC, so that Job must use the PGA worker egress subnet (`local.worker_egress_subnetwork`) and the broker-host DNS zone must exist on the application network. FastAPI's own 404 is JSON, not HTML |
| Tier 1 probe returns 401/403 | the ID-token audience is the broker URL and the experiment SA holds `run.invoker` on the broker |
| Tier 1 probe returns 503 | the broker has no ledger (Neo4j unreachable) or no signing secret |
| Every call is `cap_usd` at $0.00 | the model has no price entry; add it to the price table |
| A run hit a cap | the `EvaluationResult`/provenance records the tier, usage and cost; the review gate shows it |
