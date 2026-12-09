project_id         = "vt-gcp-00042"
region             = "us-central1"
zone               = "us-central1-a"
env                = "staging"
neo4j_machine_type = "e2-medium"
neo4j_disk_size    = 20
api_memory         = "1Gi"
api_cpu            = "1"
# Keep one instance warm. Scale-to-zero made the first visit after idle pay the
# full container start + FastAPI lifespan (Neo4j connect, reconcile_stale_runs),
# measured at 15-25 s of "Loading..." on staging. One always-on instance trades
# a small monthly cost for no cold start on the first request. See the cost
# estimate in PR "perf: warm staging instances..." and docs/operations/
# observability.md. cpu_idle keeps the idle instance on the cheaper throttled
# rate; it still serves every request with full CPU.
api_min_instances = 1
api_max_instances = 5
# The UI is the first thing a browser hits; warm it too so the shell does not
# have to start a Next.js container before the API is even called.
ui_min_instances = 1
ui_max_instances = 3

# Ingest job
ingest_job_memory  = "2Gi"
ingest_job_cpu     = "2"
ingest_job_timeout = 1800

# GitHub Actions is the deploy path. Cloud Build triggers are not in use and
# the STAGING_API_URL GitHub-secret sync is no longer needed: ADR-0006 removed
# the duplicated Neo4j credentials, and the deploy workflows read URLs from
# Cloud Run directly.
github_owner          = "djjay0131"
github_repo           = "agentic-kg"
sync_github_secrets   = false
enable_build_triggers = false

# ADR-0007: the deploy/apply identity must act as the job identities it manages.
deploy_service_account_email = "gh-deploy@vt-gcp-00042.iam.gserviceaccount.com"

# KGIS/KGCS opt-in seam (ADR-0004/ADR-0005, issue #112). These were hand-set
# per docs/operations/kgis-kgcs-staging-runbook.md and silently dropped by the
# next deploy; Terraform is now the single owner. The namespace MUST be the
# same value on the API and the ingest Job — it is the isolation boundary.
kgis_kgcs_enabled   = true
canonical_namespace = "staging"

# LLM configuration surface. These are the only place a model id is chosen;
# the API service and every LLM-calling Job read them from Terraform. See
# packages/core/src/agentic_kg/llm_config.py and the provider docs linked there.
llm_provider          = "openai"
llm_model             = "gpt-6.2-sol"
llm_reasoning_effort  = "medium"
llm_max_output_tokens = 16384
embedding_model       = "text-embedding-3-small"

# ADR-0010: research agents stay on the legacy graph on staging by default.
# Flip to "canonical" once the canonical Problem read and review queue are
# trusted; the agents never write canonical state directly.
agent_graph_source = "legacy"

# ADR-0011/ADR-0016: real Google sign-in for staging. IAP sits directly on the
# UI Cloud Run service and authenticates every request; the APPLICATION now
# decides who is authorised and with which role (in-app users).
#
# app_open_sign_in = true would grant roles/iap.httpsResourceAccessor to
# allAuthenticatedUsers instead of the per-email list, so any Google account
# could authenticate and ask for access. The per-email app_allowed_members list
# is kept and still used when the flag is false, so the change is reversible.
#
# It is TRUE now: the in-app users exist, so this is the one-line follow-up after
# #182 (deployment order in docs/operations/deploy-runbook.md). IAP admits any
# authenticated Google account and the application sends an unauthorised one to
# Request access; an admin approves it on the Users page.
#
# No new personal email is committed: when app_admin_bootstrap is empty the API
# bootstraps the already-public app_allowed_members (first entry admin, the rest
# reviewers) and Terraform always seeds the post-deploy Playwright service
# account as a reviewer. Adding/removing a tester is an admin action on the
# Users page, not a Terraform change. The per-email list is kept so reverting to
# false is a one-line apply.
app_iap_enabled     = true
app_open_sign_in    = true
app_allowed_members = ["user:djjay@vt.edu", "user:yovi26@vt.edu"]

# Durable KGIS ledger (nightly-pipeline design P0-2). The ingest Job mounts this
# bucket with a Cloud Run GCS volume and writes the ledger/evidence under the
# namespace subdirectory, so it survives scale-in instead of vanishing with
# /tmp. See infra/README.md §Durable KGIS ledger.
ingest_ledger_bucket = "vt-gcp-00042-agentic-kg-ledger-staging"
ingest_ledger_dir    = "/mnt/ledger/staging"

# Experiment execution (ADR-0010). Cloud Run has no Docker daemon, so staging
# runs the EvaluationAgent's generated code in a dedicated Cloud Run Job.
# Tier 2 needs at least experiment_tier2_timeout_seconds (1200 s), so the Job
# timeout is 1200 s here, as docs/operations/enable-real-experiments-runbook.md
# prescribes.
experiment_backend     = "cloudrun_job"
experiment_bucket      = "vt-gcp-00042-agentic-kg-experiments"
experiment_gcs_prefix  = "staging"
experiment_job_memory  = "2Gi"
experiment_job_cpu     = "1"
experiment_job_timeout = 1200

# Real experiment tiers (ADR-0014 amendment). Staging turns both on, following
# docs/operations/enable-real-experiments-runbook.md: one reviewed apply creates
# the internal broker, its identity, scoped secret/network grants, the private
# *.run.app DNS zone and (Tier 2) the curated-datasets bucket wiring. The tiers
# stay available-but-not-forced; a human still picks the tier and USD cap at the
# approve_proposal gate. prod.tfvars is unchanged.
experiment_tier1_enabled   = true
experiment_tier2_enabled   = true
experiment_datasets_bucket = "vt-gcp-00042-agentic-kg-datasets-staging"

# Nightly pipeline (nightly-pipeline P1, ADR-0008). Enabled for staging only;
# creates the runs bucket, the nightly SA, the nightly Cloud Run Job, the
# Cloud Workflows workflow and the 02:30 America/New_York Cloud Scheduler job.
# See docs/design/nightly-pipeline-contract.md.
nightly_enabled     = true
nightly_runs_bucket = "vt-gcp-00042-agentic-kg-runs-staging"
nightly_max_papers  = 50
nightly_max_llm_usd = 0
nightly_timeout     = 3600

# P2 adviser/review-queue stage. Enabled for staging; it runs after the nightly
# ingest in the same workflow. With the default legacy ingest mode there is no
# KGIS ledger, so the stage honestly reports zero candidates rather than
# inventing a queue.
nightly_curate_enabled   = true
nightly_curate_max_items = 500

# Research-progression cycle (ADR-0011). Deliberately OFF: the owner turns it
# on after reviewing the autonomy policy. Every gate is human regardless.
# Set research_cycle_enabled = true to add the nightly post-curate step; set
# research_cycle_weekly_enabled = true for the independent weekly tick.
research_cycle_enabled         = false
research_cycle_top_k           = 3
research_cycle_max_llm_usd     = 0
research_cycle_max_experiments = 10
research_cycle_timeout         = 3600
research_cycle_weekly_enabled  = false
