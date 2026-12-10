variable "project_id" {
  description = "GCP project ID"
  type        = string
}

variable "region" {
  description = "GCP region"
  type        = string
  default     = "us-central1"
}

variable "zone" {
  description = "GCP zone"
  type        = string
  default     = "us-central1-a"
}

variable "env" {
  description = "Environment name (staging, prod)"
  type        = string
}

# Networking — Neo4j is private (ADR-0006); Cloud Run reaches it via Direct
# VPC egress.
variable "network" {
  description = "VPC network the Neo4j VM and Cloud Run egress attach to"
  type        = string
  default     = "default"
}

variable "subnetwork" {
  description = "Subnetwork (in var.region) whose CIDR is allowed to reach Neo4j"
  type        = string
  default     = "default"
}

variable "neo4j_allowed_source_ranges" {
  description = <<-EOT
    Explicit CIDRs allowed to reach Neo4j on 7474/7687. Empty (the default)
    means the var.subnetwork CIDR only — never 0.0.0.0/0.
  EOT
  type        = list(string)
  default     = []
}

variable "neo4j_vpc_egress" {
  description = "Cloud Run Direct VPC egress mode (PRIVATE_RANGES_ONLY or ALL_TRAFFIC)"
  type        = string
  default     = "PRIVATE_RANGES_ONLY"

  validation {
    condition     = contains(["PRIVATE_RANGES_ONLY", "ALL_TRAFFIC"], var.neo4j_vpc_egress)
    error_message = "neo4j_vpc_egress must be PRIVATE_RANGES_ONLY or ALL_TRAFFIC."
  }
}

variable "neo4j_assign_public_ip" {
  description = <<-EOT
    Attach the VM's ephemeral public IP. Defaults to true so applying ADR-0006
    cannot replace the instance; the firewall is the ingress control. Set false
    in a maintenance window to detach it (may replace the instance).
  EOT
  type        = bool
  default     = true
}

variable "enable_iap_ssh" {
  description = "Allow tcp/22 to the Neo4j VM from the IAP range (35.235.240.0/20)"
  type        = bool
  default     = true
}

# Neo4j
variable "neo4j_machine_type" {
  description = "Machine type for Neo4j VM"
  type        = string
  default     = "e2-medium"
}

variable "neo4j_disk_size" {
  description = "Boot disk size in GB for Neo4j VM"
  type        = number
  default     = 20
}

# Cloud Run
variable "api_memory" {
  description = "Memory for API Cloud Run service"
  type        = string
  default     = "1Gi"
}

variable "api_cpu" {
  description = "CPU for API Cloud Run service"
  type        = string
  default     = "1"
}

variable "api_min_instances" {
  description = "Minimum instances for API"
  type        = number
  default     = 0
}

variable "api_max_instances" {
  description = "Maximum instances for API"
  type        = number
  default     = 5
}

# Ingest Job (Cloud Run Job)
variable "ingest_job_memory" {
  description = "Memory for ingest Cloud Run Job"
  type        = string
  default     = "2Gi"
}

variable "ingest_job_cpu" {
  description = "CPU for ingest Cloud Run Job"
  type        = string
  default     = "2"
}

variable "ingest_job_timeout" {
  description = "Timeout in seconds for ingest Cloud Run Job"
  type        = number
  default     = 1800
}

# UI (Next.js)
variable "ui_memory" {
  description = "Memory for UI Cloud Run service"
  type        = string
  default     = "512Mi"
}

variable "ui_cpu" {
  description = "CPU for UI Cloud Run service"
  type        = string
  default     = "1"
}

variable "ui_min_instances" {
  description = "Minimum instances for UI"
  type        = number
  default     = 0
}

variable "ui_max_instances" {
  description = "Maximum instances for UI"
  type        = number
  default     = 3
}

# Human sign-in (ADR-0012) ------------------------------------------------
variable "app_iap_enabled" {
  description = <<-EOT
    Put the UI Cloud Run service behind Identity-Aware Proxy and make the API
    private (invokable only by the UI runtime service account, the API-key
    check Job and the CI deploy identity). Staging sets true; this defaults
    false so a prod apply is unchanged until it is deliberately opted in.
  EOT
  type        = bool
  default     = false
}

variable "app_allowed_members" {
  description = <<-EOT
    Humans allowed through IAP, as IAM member strings ("user:email",
    "group:...", "domain:..."). Each member gets roles/iap.httpsResourceAccessor
    on the UI Cloud Run service only (project-level IAP grants are deliberately
    avoided). Used only when `app_open_sign_in = false`; with it true the
    per-email bindings are replaced by allAuthenticatedUsers (ADR-0016). When
    `app_admin_bootstrap` is empty, these emails are also the bootstrap set (the
    first becomes admin, the rest reviewer).
  EOT
  type        = list(string)
  default     = ["user:djjay@vt.edu"]
}

variable "app_open_sign_in" {
  description = <<-EOT
    When true, grant roles/iap.httpsResourceAccessor on the UI Cloud Run service
    to allAuthenticatedUsers instead of the per-email `app_allowed_members`
    list. IAP still authenticates every request; the application decides
    authorisation from the in-app user store (ADR-0016). Default false keeps the
    per-email allowlist exactly as before, so the change is reversible.
  EOT
  type        = bool
  default     = false
}

variable "app_admin_bootstrap" {
  description = <<-EOT
    Emails the API ensures exist as active admins on startup (idempotent,
    audited as `bootstrap`; never demotes an existing admin). Default empty.
    This is data, not an IAM change. When empty and `app_open_sign_in = true`,
    staging derives the bootstrap set from the already-public
    `app_allowed_members` (first entry admin) so no new personal email is
    committed.
  EOT
  type        = list(string)
  default     = []
}

variable "app_bootstrap_reviewers" {
  description = <<-EOT
    Extra emails the API seeds as active reviewers on startup. Used to migrate
    existing testers and the post-deploy Playwright service account (which
    Terraform appends automatically when app_iap_enabled is true).
  EOT
  type        = list(string)
  default     = []
}

# GitHub
variable "github_owner" {
  description = "GitHub repository owner (user or organization)"
  type        = string
  default     = ""
}

variable "github_repo" {
  description = "GitHub repository name"
  type        = string
  default     = "agentic-kg"
}

variable "github_token" {
  description = "GitHub personal access token (or use GITHUB_TOKEN env var)"
  type        = string
  sensitive   = true
  default     = ""
}

variable "sync_github_secrets" {
  description = "Whether to sync secrets to GitHub Actions"
  type        = bool
  default     = false
}

# Cloud Build
variable "enable_build_triggers" {
  description = "Whether to create Cloud Build triggers (requires GitHub connection in Cloud Build console)"
  type        = bool
  default     = false
}

# KGIS/KGCS opt-in seam (ADR-0004 / ADR-0005, issue #112)
variable "kgis_kgcs_enabled" {
  description = <<-EOT
    Opt the staging API service and ingest Job into the KGIS/KGCS migration
    path. When true, Terraform sets CANONICAL_API_ENABLED /
    KGCS_CANONICAL_NAMESPACE on the API and INGEST_MODE /
    KGIS_INGESTION_ENABLED / KGCS_RESOLUTION_ENABLED /
    KGCS_CANONICAL_NAMESPACE / INGEST_LEDGER_DIR on the ingest Job. The deploy
    workflows only roll the image, so Terraform alone owns these values.
  EOT
  type        = bool
  default     = false
}

variable "agent_graph_source" {
  description = <<-EOT
    Which graph the research agents read (ADR-0010): "legacy" (the Neo4j
    problem projection, the historical behaviour) or "canonical" (KGCS
    Canon__Problem identities at the latest epoch). Defaults to legacy so
    staging is unchanged until an operator flips it. A canonical run also
    needs the migration extra and a canonical reader; agents never write
    canonical state directly — synthesis queues review items.
  EOT
  type        = string
  default     = "legacy"

  validation {
    condition     = contains(["legacy", "canonical"], var.agent_graph_source)
    error_message = "agent_graph_source must be \"legacy\" or \"canonical\"."
  }
}

variable "canonical_namespace" {
  description = "KGCS canonical namespace, shared by the API and the ingest Job (ADR-0005 isolation boundary)"
  type        = string
  default     = "staging"
}

# LLM configuration surface (single source of truth) ---------------------------
# Every runtime model id comes from these three values. They are set on the API
# service and every LLM-calling Job, so a retired model is a Terraform change,
# not a code change. See packages/core/src/agentic_kg/llm_config.py.
variable "llm_provider" {
  description = "LLM provider: openai or anthropic"
  type        = string
  default     = "openai"

  validation {
    condition     = contains(["openai", "anthropic"], var.llm_provider)
    error_message = "llm_provider must be openai or anthropic."
  }
}

variable "llm_model" {
  description = <<-EOT
    Chat/extraction model for llm_provider. Current generally-available
    defaults: gpt-6.2-sol (OpenAI) and claude-sonnet-5-5 (Anthropic). Check the
    provider's model/deprecation page before changing.
  EOT
  type        = string
  default     = "gpt-6.2-sol"

  validation {
    condition     = length(trimspace(var.llm_model)) > 0
    error_message = "llm_model must not be empty."
  }
}

variable "llm_reasoning_effort" {
  description = <<-EOT
    Reasoning effort sent to OpenAI reasoning models on Chat Completions
    (LLM_REASONING_EFFORT). Current GPT-6.2 models default to "medium" and
    reject "none"; "low" trades some quality for latency/cost. This is set
    with llm_model so the request shape is explicit. It is ignored by
    Anthropic, whose thinking budget is not controlled here.
  EOT
  type        = string
  default     = "medium"

  validation {
    condition = contains(
      ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
      var.llm_reasoning_effort,
    )
    error_message = "llm_reasoning_effort must be a documented OpenAI reasoning effort."
  }
}

variable "llm_max_output_tokens" {
  description = <<-EOT
    Completion budget (LLM_MAX_OUTPUT_TOKENS) for every chat call. Reasoning
    tokens count against this same ceiling, so an output-sized value truncates
    a reasoning call. The default leaves room for reasoning plus a normal
    structured response; ranking is batched so no single response needs the
    model's full output window. Keep this at or below the configured model's
    documented maximum completion tokens.
  EOT
  type        = number
  default     = 16384

  validation {
    condition     = var.llm_max_output_tokens > 0 && var.llm_max_output_tokens <= 32768
    error_message = "llm_max_output_tokens must be between 1 and 32768."
  }
}

variable "embedding_model" {
  description = <<-EOT
    OpenAI embedding model. The default (text-embedding-3-small) is 1536
    dimensions and matches the existing vector index. Changing to a model with
    a different dimension requires re-indexing; do not do that implicitly.
  EOT
  type        = string
  default     = "text-embedding-3-small"

  validation {
    condition     = length(trimspace(var.embedding_model)) > 0
    error_message = "embedding_model must not be empty."
  }
}

variable "ingest_ledger_dir" {
  description = <<-EOT
    Directory the KGIS ledger/evidence writes to. The default
    "/tmp/kgis-shadow" is job-local and lost on scale-in. When
    var.ingest_ledger_bucket is set, point this at a namespaced subdirectory of
    var.ingest_ledger_mount_path (e.g. "/mnt/ledger/staging") so the ledger is
    durable in GCS.
  EOT
  type        = string
  default     = "/tmp/kgis-shadow"
}

# Durable KGIS ledger (nightly-pipeline design P0-2). Empty (the default)
# mounts no volume and keeps the ledger job-local in var.ingest_ledger_dir.
variable "ingest_ledger_bucket" {
  description = <<-EOT
    GCS bucket mounted into the ingest Job as a Cloud Run GCS volume (gcsfuse)
    for the durable KGIS ledger/evidence. Empty (the default) mounts nothing.
    Staging sets "vt-gcp-00042-agentic-kg-ledger-staging".
  EOT
  type        = string
  default     = ""
}

variable "ingest_ledger_mount_path" {
  description = "Mount path for the ledger GCS volume inside the ingest Job container"
  type        = string
  default     = "/mnt/ledger"
}

# Experiment execution backend (ADR-0010) ----------------------------------------

variable "experiment_backend" {
  description = "EvaluationAgent execution backend: docker (local default) or cloudrun_job"
  type        = string
  default     = "docker"

  validation {
    condition     = contains(["docker", "cloudrun_job"], var.experiment_backend)
    error_message = "experiment_backend must be docker or cloudrun_job."
  }
}

variable "experiment_bucket" {
  description = <<-EOT
    GCS bucket for experiment scripts, inputs and outputs. Empty (the default)
    creates no experiment Job, bucket, service account or VPC. Staging sets
    "vt-gcp-00042-agentic-kg-experiments".
  EOT
  type        = string
  default     = ""
}

variable "experiment_gcs_prefix" {
  description = "Object prefix (and IAM scope) under the experiments bucket. Use one per environment."
  type        = string
  default     = "experiments"
}

variable "experiment_subnet_cidr" {
  description = "CIDR for the dedicated experiment VPC subnet (no route to the app network)"
  type        = string
  default     = "10.60.0.0/24"
}

variable "worker_egress_subnet_cidr" {
  description = "CIDR for the ingest/worker Job's own Cloud Run egress subnet in the application VPC. It has Private Google Access on so the worker can reach the internal-only experiment broker; only created when Tier 1 is enabled. Must not overlap the auto-mode default subnet (10.128.0.0/9)."
  type        = string
  default     = "10.61.0.0/24"
}

variable "experiment_job_memory" {
  description = "Memory cap for the experiment Cloud Run Job"
  type        = string
  default     = "2Gi"
}

variable "experiment_job_cpu" {
  description = "CPU cap for the experiment Cloud Run Job"
  type        = string
  default     = "1"
}

variable "experiment_job_timeout" {
  description = "Maximum runtime in seconds for one experiment Cloud Run Job execution"
  type        = number
  default     = 300
}

variable "experiment_tier1_enabled" {
  description = "Create and wire the internal experiment broker (Tier 1). Default false; flipping it is the single reviewed apply that enables real-model experiments."
  type        = bool
  default     = false
}

variable "experiment_tier2_enabled" {
  description = "Also expose curated read-only datasets (Tier 2). Requires experiment_tier1_enabled. Default false."
  type        = bool
  default     = false
}

variable "experiment_broker_min_instances" {
  description = "Minimum broker Cloud Run instances (0 scales to zero between runs)."
  type        = number
  default     = 0
}

variable "experiment_broker_max_instances" {
  description = "Maximum broker Cloud Run instances. The durable ledger keeps caps correct across instances."
  type        = number
  default     = 3
}

variable "experiment_broker_memory" {
  description = "Memory limit for the broker service."
  type        = string
  default     = "512Mi"
}

variable "experiment_broker_cpu" {
  description = "CPU limit for the broker service."
  type        = string
  default     = "1"
}

# Experiment tiers (ADR-0014) ---------------------------------------------------
# Tier 0 stays the default. Tier 1 needs the broker token secret plus a network
# path; Tier 2 also needs the curated datasets bucket. Every value is empty/false
# by default, so an environment that has not opted in creates nothing and the
# evaluation degrades to Tier 0.

variable "experiment_broker_url" {
  description = "Internal broker base URL the worker mints against and the sandbox calls. Empty disables Tier 1."
  type        = string
  default     = ""
}

variable "experiment_broker_audience" {
  description = "Audience of the experiment identity token the sandbox presents to the broker."
  type        = string
  default     = ""
}

variable "experiment_broker_cidr" {
  description = "CIDR of the broker's internal endpoint. The experiment VPC gets a TCP/443 egress allow to this range only. Empty creates no rule."
  type        = string
  default     = ""
}

variable "experiment_allowed_models" {
  description = "Comma-separated broker model allow-list. Empty uses the code default."
  type        = string
  default     = ""
}

variable "experiment_broker_allowed_callers" {
  description = "Comma-separated service-account emails allowed to call the broker. Empty means the broker accepts any verified caller (not recommended in prod)."
  type        = string
  default     = ""
}

variable "experiment_broker_token_secret_id" {
  description = "Secret Manager secret id for the broker run-token signing key. The API/worker read it; the sandbox never does."
  type        = string
  default     = "EXPERIMENT_BROKER_TOKEN_SECRET"
}

variable "experiment_broker_token_ttl_seconds" {
  description = "Lifetime of a minted run token, in seconds."
  type        = number
  default     = 1800
}

variable "experiment_cap_max_requests" {
  description = "Default per-run brokered request cap (the human may lower it at the gate)."
  type        = number
  default     = 40
}

variable "experiment_cap_max_input_tokens" {
  description = "Default per-run input-token cap."
  type        = number
  default     = 60000
}

variable "experiment_cap_max_output_tokens" {
  description = "Default per-run output-token cap."
  type        = number
  default     = 20000
}

variable "experiment_cap_max_usd" {
  description = "Default per-run USD cap (the human may edit the approved budget)."
  type        = number
  default     = 0.5
}

variable "experiment_cap_wall_clock_seconds" {
  description = "Default per-run wall-clock cap."
  type        = number
  default     = 900
}

variable "experiment_tier2_timeout_seconds" {
  description = "Per-tier wall budget for a Tier 2 experiment (the Job timeout must be at least this)."
  type        = number
  default     = 1200
}

variable "experiment_tier2_memory" {
  description = "Per-tier memory limit for a Tier 2 experiment."
  type        = string
  default     = "4Gi"
}

variable "experiment_datasets_bucket" {
  description = "Read-only curated datasets bucket. Empty disables Tier 2 dataset downloads (bundled fixtures still work)."
  type        = string
  default     = ""
}

variable "experiment_datasets_prefix" {
  description = "Object prefix under the datasets bucket the experiment SA may read."
  type        = string
  default     = "datasets"
}

# =============================================================================
# Nightly pipeline (nightly-pipeline P1, ADR-0008)
# =============================================================================
# The whole nightly stack is gated by nightly_enabled. Default false so a prod
# apply (or any environment that has not opted in) creates nothing.
variable "nightly_enabled" {
  description = "Create the nightly pipeline (runs bucket, SA, Job, Workflow, Scheduler). Default false."
  type        = bool
  default     = false
}

variable "nightly_runs_bucket" {
  description = "GCS bucket for PipelineRun JSON reports. Empty disables the runs bucket and volume. Staging sets vt-gcp-00042-agentic-kg-runs-staging."
  type        = string
  default     = ""
}

variable "nightly_runs_mount_path" {
  description = "Mount path for the runs GCS volume inside the nightly Job container."
  type        = string
  default     = "/mnt/runs"
}

variable "nightly_catalog_path" {
  description = "Path to ingest-queries.yaml inside the Job image."
  type        = string
  default     = "/app/config/ingest-queries.yaml"
}

variable "nightly_max_papers" {
  description = "Default paper budget for one night (NIGHTLY_MAX_PAPERS)."
  type        = number
  default     = 50
}

variable "nightly_max_llm_usd" {
  description = "Estimated-USD budget for one night (NIGHTLY_MAX_LLM_USD). <= 0 disables the cap."
  type        = number
  default     = 0
}

variable "nightly_timeout" {
  description = "Timeout in seconds for the nightly Cloud Run Job."
  type        = number
  default     = 3600
}

variable "nightly_service_account_email" {
  description = <<-EOT
    Runtime + OAuth service account for the nightly pipeline. Empty (the
    default) creates agentic-kg-nightly@. Set this to an existing SA (e.g. the
    compute runtime SA) when the applying principal cannot create service
    accounts — the documented ADR-0008 fallback.
  EOT
  type        = string
  default     = ""
}

variable "nightly_ingest_mode" {
  description = "Backend for the nightly pipeline: \"legacy\" (query-driven S2/arXiv acquisition + extraction) or \"kgis_kgcs\" (replays the committed corpus until live KGIS acquisition exists)."
  type        = string
  default     = "legacy"
  validation {
    condition     = contains(["legacy", "kgis_kgcs"], var.nightly_ingest_mode)
    error_message = "nightly_ingest_mode must be legacy or kgis_kgcs."
  }
}

variable "nightly_notify_enabled" {
  description = "Create the email notification channel and the completed/failed log-based alert policies for the nightly pipeline. Requires nightly_enabled."
  type        = bool
  default     = true
}

variable "nightly_curate_enabled" {
  description = "Add the adviser/review-queue stage after the nightly ingest (Cloud Run Job agentic-kg-adviser-<env> + workflow step). Default true. It no-ops honestly when the run's ingest path wrote no KGIS ledger."
  type        = bool
  default     = true
}

variable "notify_email" {
  description = "Recipient email address for nightly pipeline run notifications."
  type        = string
  default     = "djjay@vt.edu"
}

variable "nightly_curate_max_items" {
  description = "Maximum candidates the adviser stage grades in one invocation (NIGHTLY_CURATE_MAX_ITEMS)."
  type        = number
  default     = 500
}

# Research-progression cycle (closed loop). Off by default: an owner turns it
# on after ADR-0012. Every gate is human regardless of this flag.
variable "research_cycle_enabled" {
  description = "Run the scheduled research-progression cycle (Cloud Run Job + nightly Workflow step). Default false."
  type        = bool
  default     = false
}

variable "research_cycle_top_k" {
  description = "Maximum workflows one cycle starts (RESEARCH_CYCLE_TOP_K)."
  type        = number
  default     = 3
}

variable "research_cycle_max_llm_usd" {
  description = "Estimated-USD budget for one cycle (RESEARCH_CYCLE_MAX_LLM_USD). <= 0 disables the cap."
  type        = number
  default     = 0
}

variable "research_cycle_max_experiments" {
  description = "Maximum workflow evaluations one cycle may admit (RESEARCH_CYCLE_MAX_EXPERIMENTS)."
  type        = number
  default     = 10
}

variable "research_cycle_timeout" {
  description = "Timeout in seconds for the research-cycle Cloud Run Job and its wall-time cap."
  type        = number
  default     = 3600
}

variable "research_cycle_weekly_enabled" {
  description = "Add an independent weekly Cloud Scheduler tick that invokes the research-cycle Job directly."
  type        = bool
  default     = false
}

variable "research_cycle_weekly_schedule" {
  description = "Cron for the optional weekly research-cycle tick (America/New_York)."
  type        = string
  default     = "0 3 * * 0"
}

# ADR-0007: identities for secret handling ---------------------------------------

variable "wif_pool_id" {
  description = "Workload Identity Pool that GitHub Actions authenticates through (scripts/setup_wif_deploy.sh)"
  type        = string
  default     = "github"
}

variable "wif_repository" {
  description = "owner/name of the repository whose workflows may impersonate the CI vendor-key reader"
  type        = string
  default     = "djjay0131/agentic-kg"
}

variable "deploy_service_account_email" {
  description = "Service account the GitHub workflows deploy as (needs actAs on job identities)"
  type        = string
  default     = ""
}
