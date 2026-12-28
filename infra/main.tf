# =============================================================================
# GCP APIs
# =============================================================================
resource "google_project_service" "apis" {
  for_each = toset([
    "cloudresourcemanager.googleapis.com",
    "compute.googleapis.com",
    "run.googleapis.com",
    "cloudbuild.googleapis.com",
    "artifactregistry.googleapis.com",
    "secretmanager.googleapis.com",
    "iam.googleapis.com",
    # Human sign-in (ADR-0012): IAP directly on the UI Cloud Run service.
    "iap.googleapis.com",
    # Private DNS zone so the experiment VPC resolves *.run.app to the Private
    # Google Access VIP it is already allowed to reach (ADR-0014 amendment).
    "dns.googleapis.com",
    # Nightly pipeline (ADR-0008): Cloud Workflows orchestrates the nightly Job
    # and Cloud Scheduler triggers it at 02:30 America/New_York.
    "workflows.googleapis.com",
    "cloudscheduler.googleapis.com",
    # Nightly run notifications: a log-based alert on the Job's structured
    # pipeline_run_completed / pipeline_run_failed event.
    "logging.googleapis.com",
    "monitoring.googleapis.com",
  ])

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# =============================================================================
# Artifact Registry
# =============================================================================
resource "google_artifact_registry_repository" "docker" {
  location      = var.region
  repository_id = "agentic-kg"
  format        = "DOCKER"
  description   = "Agentic KG Docker images"

  depends_on = [google_project_service.apis]
}

# =============================================================================
# Neo4j password
# =============================================================================
# The password VALUE is deliberately NOT managed by Terraform any more. The
# Secret Manager container `google_secret_manager_secret.neo4j_password` is
# still managed (created/replicated by Terraform); the ENABLED version inside
# it is owned by `.github/workflows/rotate-neo4j-password.yml` (ADR-0006).
# Terraform must never write a version back, or it would fight the rotation.
# See the ADR-0006 consequences and infra/README.md §Neo4j credential ownership.

# =============================================================================
# Neo4j Compute Engine VM
# =============================================================================
resource "google_compute_instance" "neo4j" {
  name         = "agentic-kg-neo4j-${var.env}"
  machine_type = var.neo4j_machine_type
  zone         = var.zone
  tags         = ["neo4j-server"]

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = var.neo4j_disk_size
      type  = "pd-ssd"
    }
  }

  # The firewall, not the absence of a NAT IP, is the ingress control.
  # `neo4j_assign_public_ip` defaults to true so that applying ADR-0006
  # cannot replace the instance; with the firewall closed the address is
  # unreachable. Detaching it is a documented follow-up.
  network_interface {
    network = var.network

    dynamic "access_config" {
      for_each = var.neo4j_assign_public_ip ? [1] : []
      content {} # Ephemeral public IP
    }
  }

  shielded_instance_config {
    enable_secure_boot = true
  }

  # Adoption safety (see infra/imports.tf): these attributes either force a new
  # resource or would mutate a running, already-provisioned VM. They are set on
  # fresh creates but left as-is on the adopted staging VM.
  #
  #   metadata                  — the live VM carries `startup-script` and
  #                               possibly console-managed ssh-keys; Terraform
  #                               does not need to reconcile them.
  #   metadata_startup_script   — provider ForceNew: the live attribute is not
  #                               returned on import, so Terraform would propose
  #                               a destroy/recreate to "fix" the drift.
  #   boot_disk                 — initialize_params image/size/type churn against
  #                               the live disk (`debian-12` is a family alias).
  #   shielded_instance_config  — not ForceNew, but changing it requires stopping
  #                               the VM (provider errors without
  #                               allow_stopping_for_update). Adoption must not
  #                               stop Neo4j. Fresh environments still get
  #                               secure boot from the block below at create.
  #
  # network_interface / access_config stay managed: the firewall and ADR-0006
  # depend on the NIC's network and tag, and the VM NIC stays as-is.
  lifecycle {
    prevent_destroy = true
    ignore_changes = [
      metadata,
      metadata_startup_script,
      boot_disk,
      shielded_instance_config,
    ]
  }

  metadata_startup_script = <<-SCRIPT
    #!/bin/bash
    set -e

    # Install Neo4j 5.x
    apt-get update
    apt-get install -y curl gnupg
    curl -fsSL https://debian.neo4j.com/neotechnology.gpg.key | gpg --dearmor -o /usr/share/keyrings/neo4j.gpg
    echo 'deb [signed-by=/usr/share/keyrings/neo4j.gpg] https://debian.neo4j.com stable 5' > /etc/apt/sources.list.d/neo4j.list
    apt-get update
    apt-get install -y neo4j || apt-get install -y neo4j=1:5.15.0

    # Configure
    cat >> /etc/neo4j/neo4j.conf <<EOF
    server.default_listen_address=0.0.0.0
    server.bolt.listen_address=0.0.0.0:7687
    server.http.listen_address=0.0.0.0:7474
    server.memory.heap.initial_size=512m
    server.memory.heap.max_size=1G
    server.memory.pagecache.size=512m
    dbms.security.procedures.unrestricted=apoc.*
    dbms.security.procedures.allowlist=apoc.*
    EOF

    # Seed the initial password from Secret Manager. Terraform no longer
    # generates or writes it; the operator (or the rotation workflow) creates
    # the first NEO4J_PASSWORD version before the VM is created. The VM's
    # default compute service account holds roles/secretmanager.secretAccessor.
    NEO4J_PASSWORD_SECRET="${local.neo4j_password_secret_id}"
    PROJECT_ID=$(curl -s "http://metadata.google.internal/computeMetadata/v1/project/project-id" -H "Metadata-Flavor: Google")
    TOKEN=$(curl -s "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token" -H "Metadata-Flavor: Google" | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
    NEO4J_PWD=$(curl -s "https://secretmanager.googleapis.com/v1/projects/$PROJECT_ID/secrets/$NEO4J_PASSWORD_SECRET/versions/latest:access" -H "Authorization: Bearer $TOKEN" | python3 -c 'import base64,json,sys; print(base64.b64decode(json.load(sys.stdin)["payload"]["data"]).decode())')
    neo4j-admin dbms set-initial-password "$NEO4J_PWD"

    systemctl enable neo4j
    systemctl start neo4j
  SCRIPT

  depends_on = [google_project_service.apis]
}

# =============================================================================
# Network — the subnetwork Neo4j and Cloud Run egress share
# =============================================================================
data "google_compute_subnetwork" "neo4j" {
  name    = var.subnetwork
  region  = var.region
  project = var.project_id
}

locals {
  # Default to the subnetwork CIDR so Neo4j is reachable only from inside the
  # VPC (Cloud Run Direct VPC egress sources from this range). ADR-0006. When
  # Tier 1 is on the worker Job egresses from its own PGA subnet, so that CIDR
  # is allowed too (still a private range, never 0.0.0.0/0).
  neo4j_source_ranges = length(var.neo4j_allowed_source_ranges) > 0 ? (
    var.neo4j_allowed_source_ranges
    ) : compact([
      data.google_compute_subnetwork.neo4j.ip_cidr_range,
      try(google_compute_subnetwork.worker_egress[0].ip_cidr_range, ""),
  ])

  # Secret IDs are env-scoped once, here, and reused by the containers and the
  # VM bootstrap so prod's `_PROD` suffix cannot drift between them.
  neo4j_uri_secret_id                = "NEO4J_URI${var.env == "prod" ? "_PROD" : ""}"
  neo4j_password_secret_id           = "NEO4J_PASSWORD${var.env == "prod" ? "_PROD" : ""}"
  neo4j_password_next_secret_id      = "NEO4J_PASSWORD_NEXT${var.env == "prod" ? "_PROD" : ""}"
  semantic_scholar_api_key_secret_id = "SEMANTIC_SCHOLAR_API_KEY${var.env == "prod" ? "_PROD" : ""}"
  api_key_secret_id                  = "API_KEY${var.env == "prod" ? "_PROD" : ""}"

  # The one LLM configuration surface. Every container that calls a model (or
  # embeds text) gets these three values, so no source file carries a default
  # model id that can silently drift from production.
  llm_env = {
    LLM_PROVIDER          = var.llm_provider
    LLM_MODEL             = var.llm_model
    LLM_REASONING_EFFORT  = var.llm_reasoning_effort
    LLM_MAX_OUTPUT_TOKENS = tostring(var.llm_max_output_tokens)
    EMBEDDING_MODEL       = var.embedding_model
  }

  # Referenced by both services' env, so it must not depend on either resource
  # (the API -> UI -> API dependency would be a cycle).
  ui_service_name = "agentic-kg-ui-${var.env}"

  # Placeholder value seeded as the first version of the S2 key secret so the
  # ingest Job can be created before the sync workflow runs (Cloud Run refuses
  # an env that references `<secret>:latest` with no versions). The client
  # treats this exact value as "no key" — see
  # packages/core/src/agentic_kg/data_acquisition/config.py.
  semantic_scholar_api_key_placeholder = "unset-seed-not-an-api-key"

  # Same shape for the R-3 API key (ADR-0007, spec C5/AC-6). It is PUBLIC —
  # never a credential. The API treats it as "auth not configured" and returns
  # 503 on gated routes until the rotation Job installs a real version.
  api_key_placeholder = "unset-seed-not-an-api-key"

  # In-app user bootstrap (ADR-0016). Bootstrap is data, not IAM: Terraform
  # passes emails to the API, which ensures each exists. When no explicit admin
  # list is set the already-public `app_allowed_members` list is reused (first
  # entry admin, the rest reviewers), so no new personal email is committed.
  app_allowed_human_emails = [
    for member in var.app_allowed_members : trimprefix(member, "user:")
    if startswith(member, "user:")
  ]
  app_admin_bootstrap_emails = (
    length(var.app_admin_bootstrap) > 0
    ? var.app_admin_bootstrap
    : (
      length(local.app_allowed_human_emails) > 0
      ? [local.app_allowed_human_emails[0]]
      : []
    )
  )
  app_derived_reviewer_emails = (
    length(var.app_admin_bootstrap) > 0 || length(local.app_allowed_human_emails) == 0
    ? []
    : slice(
      local.app_allowed_human_emails,
      1,
      length(local.app_allowed_human_emails)
    )
  )
  app_bootstrap_reviewer_emails = distinct(concat(
    local.app_derived_reviewer_emails,
    var.app_bootstrap_reviewers,
    var.app_iap_enabled ? [one(google_service_account.e2e[*].email)] : [],
  ))

  # Experiment tier 1/2 enablement (ADR-0014 amendment). One flag per tier,
  # false by default. Flipping tier1 creates the broker service, its identity,
  # its scoped secret/network grants and the private DNS zone; tier2 also
  # creates the curated-datasets wiring. Nothing else in the stack changes.
  experiment_tier1_enabled = var.experiment_tier1_enabled
  experiment_tier2_enabled = var.experiment_tier1_enabled && var.experiment_tier2_enabled
  experiment_broker_name   = "agentic-kg-broker-${var.env}"
  # The Cloud Run URL is deterministic for v2:
  # https://SERVICE-PROJECT_NUMBER.REGION.run.app. We compute it rather than
  # read the resource's own `uri`, which would be a self-reference cycle when
  # the service needs its own audience. An explicit var still overrides it.
  experiment_broker_url = (
    var.experiment_broker_url != ""
    ? var.experiment_broker_url
    : "https://${local.experiment_broker_name}-${data.google_project.current.number}.${var.region}.run.app"
  )
  experiment_broker_audience = (
    var.experiment_broker_audience != ""
    ? var.experiment_broker_audience
    : local.experiment_broker_url
  )
  # Fail closed to the two machine identities that already hold the signing
  # secret: the experiment sandbox (chat/embed) and the default compute
  # identity that runs the workflow/ingest Job (authoritative usage read and the
  # deploy sandbox-check probe). An owner may add more. The broker still
  # requires a valid run token and enforces the caps, so this does not let
  # either identity spend outside an approved run.
  experiment_broker_allowed_callers = (
    var.experiment_broker_allowed_callers != ""
    ? var.experiment_broker_allowed_callers
    : join(",", compact([
      coalesce(one(google_service_account.experiment[*].email), ""),
      "${data.google_project.current.number}-compute@developer.gserviceaccount.com",
    ]))
  )
}

# =============================================================================
# Firewall — allow Neo4j ports from inside the VPC only
# =============================================================================
resource "google_compute_firewall" "neo4j" {
  name        = "allow-neo4j-${var.env}"
  network     = var.network
  description = "Neo4j bolt/http from the VPC subnetwork only. Never 0.0.0.0/0. See ADR-0006."

  allow {
    protocol = "tcp"
    ports    = ["7474", "7687"]
  }

  source_ranges = local.neo4j_source_ranges
  target_tags   = ["neo4j-server"]

  depends_on = [google_project_service.apis]
}

# Optional break-glass SSH via Identity-Aware Proxy. IAP is allowed on 22
# ONLY — never on 7474/7687. See ADR-0006.
resource "google_compute_firewall" "neo4j_iap_ssh" {
  count       = var.enable_iap_ssh ? 1 : 0
  name        = "allow-iap-ssh-neo4j-${var.env}"
  network     = var.network
  description = "SSH to the Neo4j VM through IAP only (tcp/22, IAP range). See ADR-0006."

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }

  source_ranges = ["35.235.240.0/20"]
  target_tags   = ["neo4j-server"]

  depends_on = [google_project_service.apis]
}

# =============================================================================
# Secrets
# =============================================================================
resource "google_secret_manager_secret" "neo4j_uri" {
  secret_id = local.neo4j_uri_secret_id

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

# Intentionally a NEW Secret Manager version on each apply: the container is
# imported (infra/imports.tf) but this version is not, so applying points
# `latest` at the VM's internal VPC address without replacing the container.
# See ADR-0006.
resource "google_secret_manager_secret_version" "neo4j_uri" {
  secret = google_secret_manager_secret.neo4j_uri.id
  # Internal VPC address: Cloud Run reaches it through Direct VPC egress.
  # See ADR-0006.
  secret_data = "bolt://${google_compute_instance.neo4j.network_interface[0].network_ip}:7687"
}

# The CONTAINER is managed; the password VALUE is not. No
# `google_secret_manager_secret_version.neo4j_password` exists on purpose —
# the rotation workflow owns the enabled version (ADR-0006). Adding one here
# would fight the rotation and re-introduce a Terraform-known credential.
resource "google_secret_manager_secret" "neo4j_password" {
  secret_id = local.neo4j_password_secret_id

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

# Semantic Scholar API key. Terraform creates the CONTAINER only. The vendor
# issues the value, so the owner adds it directly as a new version in Secret
# Manager — its only home (ADR-0007) — and roll-vendor-keys.yml rolls the
# consumers onto it without reading it. No credential enters state.
resource "google_secret_manager_secret" "semantic_scholar_api_key" {
  secret_id = local.semantic_scholar_api_key_secret_id

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

# Seed the placeholder version so the ingest Job's `:latest` reference is
# valid at create/update time (Cloud Run refuses a secret ref with no
# versions). The sync workflow writes the real key as a NEW version on top;
# this one is then disabled by that workflow. ignore_changes keeps Terraform
# from re-enabling or rewriting it, and ABANDON means a destroy never deletes
# real key material.
resource "google_secret_manager_secret_version" "semantic_scholar_api_key_seed" {
  secret          = google_secret_manager_secret.semantic_scholar_api_key.id
  secret_data     = local.semantic_scholar_api_key_placeholder
  deletion_policy = "ABANDON"

  lifecycle {
    ignore_changes = [secret_data, enabled]
  }
}

# API key for the gated R-3 endpoints (spec C5/AC-6, ADR-0007). Terraform owns
# the CONTAINER and a public placeholder seed only; the enabled value is
# generated inside GCP by the rotate-api-key Job and never enters state.
resource "google_secret_manager_secret" "api_key" {
  secret_id = local.api_key_secret_id

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

# Seed version so the API service can be created with an `API_KEY:latest`
# reference. Same lifecycle guards as the Neo4j seed: Terraform never rewrites
# or re-enables it, and ABANDON means a destroy never deletes key material.
resource "google_secret_manager_secret_version" "api_key_seed" {
  secret          = google_secret_manager_secret.api_key.id
  secret_data     = local.api_key_placeholder
  deletion_policy = "ABANDON"

  lifecycle {
    ignore_changes = [secret_data, enabled]
  }
}

# Broker run-token signing key (ADR-0014). Terraform owns the CONTAINER and a
# PUBLIC placeholder seed only; a generated version is installed by the owner /
# automated rotation and never enters state. The broker treats the placeholder
# as "not configured", so a public seed cannot sign a real token.
resource "google_secret_manager_secret" "experiment_broker_token" {
  count = local.experiment_tier1_enabled ? 1 : 0

  secret_id = var.experiment_broker_token_secret_id

  replication {
    auto {}
  }

  # rotate-experiment-broker-token.yml owns the `previous` version alias at run
  # time: it points the alias at the superseded key so the broker verifies the
  # current and previous keys while cutting over. Terraform declares no alias,
  # so an apply would otherwise clear it (the 2026-12-09 concurrent apply
  # dropped `version_aliases.previous = "1"`). The API_KEY, Neo4j and vendor-key
  # secrets set no alias — their workflows only add/disable versions — so only
  # this container needs the guard.
  lifecycle {
    ignore_changes = [version_aliases]
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "experiment_broker_token_seed" {
  count = local.experiment_tier1_enabled ? 1 : 0

  secret          = google_secret_manager_secret.experiment_broker_token[0].id
  secret_data     = "unset-seed-not-a-signing-key"
  deletion_policy = "ABANDON"

  lifecycle {
    ignore_changes = [secret_data, enabled]
  }
}

# =============================================================================
# IAM — Cloud Run service account can read secrets
# =============================================================================
data "google_project" "current" {}

resource "google_project_iam_member" "secret_accessor" {
  project = var.project_id
  role    = "roles/secretmanager.secretAccessor"
  member  = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"

  depends_on = [google_project_service.apis]
}

# The project-level binding above already lets the Job's runtime SA read every
# secret, so this is belt-and-braces. It is declared anyway so the S2 key's
# accessor is visible in the plan and survives any future narrowing of the
# project-level grant.
resource "google_secret_manager_secret_iam_member" "semantic_scholar_api_key_accessor" {
  secret_id = google_secret_manager_secret.semantic_scholar_api_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"

  depends_on = [google_project_service.apis]
}

# Cloud Run Direct VPC egress runs as this service account; it needs
# networkUser to attach to the subnetwork. ADR-0006.
resource "google_project_iam_member" "network_user" {
  project = var.project_id
  role    = "roles/compute.networkUser"
  member  = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"

  depends_on = [google_project_service.apis]
}

# =============================================================================
# Cloud Run — API service
# =============================================================================
resource "google_cloud_run_v2_service" "api" {
  name     = "agentic-kg-api-${var.env}"
  location = var.region

  template {
    scaling {
      min_instance_count = var.api_min_instances
      max_instance_count = var.api_max_instances
    }

    # Direct VPC egress: Neo4j is private, public APIs still use managed
    # egress. ADR-0006.
    vpc_access {
      network_interfaces {
        network    = var.network
        subnetwork = data.google_compute_subnetwork.neo4j.id
      }
      egress = var.neo4j_vpc_egress
    }

    containers {
      image = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/api:latest"

      ports {
        container_port = 8000
      }

      resources {
        limits = {
          memory = var.api_memory
          cpu    = var.api_cpu
        }
        # Startup CPU boost gives a cold instance more CPU while the process
        # imports modules and opens Neo4j, so a scale-from-zero or a new
        # revision becomes ready sooner.
        startup_cpu_boost = true
        # CPU throttling: an idle warm instance (min_instance_count > 0) is
        # billed at the cheaper "idle" rate; it still gets full CPU while it is
        # handling a request or starting up. This is what makes keeping one
        # instance warm affordable.
        cpu_idle = true
      }

      # Startup probe: a revision only receives traffic once the lightweight
      # /health liveness endpoint answers. /health deliberately does not touch
      # Neo4j (that is /ready), so a slow database cannot keep a healthy
      # revision out of rotation.
      startup_probe {
        http_get {
          path = "/health"
          port = 8000
        }
        initial_delay_seconds = 0
        period_seconds        = 2
        timeout_seconds       = 2
        failure_threshold     = 15
      }

      env {
        name = "NEO4J_URI"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.neo4j_uri.secret_id
            version = "latest"
          }
        }
      }

      env {
        name = "NEO4J_PASSWORD"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.neo4j_password.secret_id
            version = "latest"
          }
        }
      }

      env {
        name = "OPENAI_API_KEY"
        value_source {
          secret_key_ref {
            secret  = "OPENAI_API_KEY"
            version = "latest"
          }
        }
      }

      env {
        name = "ANTHROPIC_API_KEY"
        value_source {
          secret_key_ref {
            secret  = "ANTHROPIC_API_KEY"
            version = "latest"
          }
        }
      }

      dynamic "env" {
        for_each = local.llm_env
        content {
          name  = env.key
          value = env.value
        }
      }

      # R-3 gated endpoints (spec C5). Public read endpoints stay public; the
      # dependency fails closed (503) while this holds the placeholder seed.
      env {
        name = "API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.api_key.secret_id
            version = "latest"
          }
        }
      }

      # Human identity (ADR-0012). Staging is `iap`: decisions must carry a
      # verified IAP assertion whose audience is the UI service. Dev keeps the
      # historical X-User-ID fallback. Terraform owns this so a deploy that
      # rolls the image cannot silently downgrade it.
      env {
        name  = "AUTH_MODE"
        value = var.app_iap_enabled ? "iap" : "dev"
      }

      dynamic "env" {
        for_each = var.app_iap_enabled ? [1] : []
        content {
          name  = "IAP_AUDIENCE"
          value = "/projects/${data.google_project.current.number}/locations/${var.region}/services/${local.ui_service_name}"
        }
      }

      # In-app user bootstrap (ADR-0016). The API ensures each email exists on
      # startup, idempotently and audited. This is data, not an IAM change; the
      # post-deploy test service account is seeded as a reviewer so the browser
      # suite keeps passing.
      env {
        name  = "APP_ADMIN_BOOTSTRAP"
        value = join(",", local.app_admin_bootstrap_emails)
      }

      env {
        name  = "APP_BOOTSTRAP_REVIEWERS"
        value = join(",", compact(local.app_bootstrap_reviewer_emails))
      }

      # A private-API machine caller is a viewer by default; its only mutating
      # access is the explicit MACHINE_ALLOWED_ROUTES set in the app
      # (authorisation.py) and it can never perform a human-decision route.
      env {
        name  = "AUTH_MACHINE_ROLE"
        value = "viewer"
      }

      # GCP config for Cloud Run Jobs trigger
      env {
        name  = "GCP_PROJECT"
        value = var.project_id
      }

      env {
        name  = "GCP_REGION"
        value = var.region
      }

      env {
        name  = "GCP_ENV"
        value = var.env
      }

      # Experiment execution backend. Terraform sets `cloudrun_job` in staging
      # because a Cloud Run service has no Docker daemon (ADR-0010). The API
      # only receives the bucket/job coordinates when the Job exists.
      env {
        name  = "EXPERIMENT_BACKEND"
        value = var.experiment_backend
      }

      dynamic "env" {
        for_each = var.experiment_bucket != "" ? [1] : []
        content {
          name  = "EXPERIMENT_GCS_BUCKET"
          value = var.experiment_bucket
        }
      }

      dynamic "env" {
        for_each = var.experiment_bucket != "" ? [1] : []
        content {
          name  = "EXPERIMENT_GCS_PREFIX"
          value = var.experiment_gcs_prefix
        }
      }

      dynamic "env" {
        for_each = var.experiment_bucket != "" ? [1] : []
        content {
          name  = "EXPERIMENT_GCS_ENDPOINT"
          value = "https://private.googleapis.com"
        }
      }

      dynamic "env" {
        for_each = var.experiment_bucket != "" ? [1] : []
        content {
          name  = "EXPERIMENT_JOB_NAME"
          value = google_cloud_run_v2_job.experiment[0].name
        }
      }

      # Experiment tiers (ADR-0014). The API/worker mints a short-lived run
      # token with the signing secret; the sandbox never receives the secret.
      dynamic "env" {
        for_each = local.experiment_tier1_enabled ? [1] : []
        content {
          name  = "EXPERIMENT_BROKER_URL"
          value = local.experiment_broker_url
        }
      }

      dynamic "env" {
        for_each = local.experiment_tier1_enabled ? [1] : []
        content {
          name  = "EXPERIMENT_BROKER_AUDIENCE"
          value = local.experiment_broker_audience
        }
      }

      dynamic "env" {
        for_each = local.experiment_tier1_enabled ? [1] : []
        content {
          name = "EXPERIMENT_BROKER_TOKEN_SECRET"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.experiment_broker_token[0].secret_id
              version = "latest"
            }
          }
        }
      }

      dynamic "env" {
        for_each = var.experiment_allowed_models != "" ? [1] : []
        content {
          name  = "EXPERIMENT_ALLOWED_MODELS"
          value = var.experiment_allowed_models
        }
      }

      dynamic "env" {
        for_each = local.experiment_tier1_enabled ? [1] : []
        content {
          name  = "EXPERIMENT_BROKER_ALLOWED_CALLERS"
          value = local.experiment_broker_allowed_callers
        }
      }

      dynamic "env" {
        for_each = local.experiment_tier2_enabled && var.experiment_datasets_bucket != "" ? [1] : []
        content {
          name  = "EXPERIMENT_DATASETS_BUCKET"
          value = var.experiment_datasets_bucket
        }
      }

      dynamic "env" {
        for_each = local.experiment_tier2_enabled && var.experiment_datasets_bucket != "" ? [1] : []
        content {
          name  = "EXPERIMENT_DATASETS_PREFIX"
          value = var.experiment_datasets_prefix
        }
      }

      env {
        name  = "EXPERIMENT_MAX_REQUESTS"
        value = tostring(var.experiment_cap_max_requests)
      }

      env {
        name  = "EXPERIMENT_MAX_INPUT_TOKENS"
        value = tostring(var.experiment_cap_max_input_tokens)
      }

      env {
        name  = "EXPERIMENT_MAX_OUTPUT_TOKENS"
        value = tostring(var.experiment_cap_max_output_tokens)
      }

      env {
        name  = "EXPERIMENT_MAX_USD"
        value = tostring(var.experiment_cap_max_usd)
      }

      env {
        name  = "EXPERIMENT_WALL_CLOCK_SECONDS"
        value = tostring(var.experiment_cap_wall_clock_seconds)
      }

      env {
        name  = "EXPERIMENT_RUN_TOKEN_TTL_SECONDS"
        value = tostring(var.experiment_broker_token_ttl_seconds)
      }

      env {
        name  = "CORS_ORIGINS"
        value = "*"
      }

      # ADR-0010: the research agents' graph source. Terraform owns it so a
      # deploy that only rolls the image cannot silently flip it.
      env {
        name  = "AGENT_GRAPH_SOURCE"
        value = var.agent_graph_source
      }

      # KGIS/KGCS opt-in seam (ADR-0004/ADR-0005, issue #112). Declared here so
      # the deploy workflows — which now roll the image only — cannot drop them.
      dynamic "env" {
        for_each = var.kgis_kgcs_enabled ? [1] : []
        content {
          name  = "CANONICAL_API_ENABLED"
          value = "1"
        }
      }

      dynamic "env" {
        for_each = var.kgis_kgcs_enabled ? [1] : []
        content {
          name  = "KGCS_CANONICAL_NAMESPACE"
          value = var.canonical_namespace
        }
      }
    }
  }

  # The image and the deploy-stamped revision labels/annotations are owned by
  # `.github/workflows/deploy-*.yml`; Terraform owns everything else. See the
  # ownership table in infra/README.md.
  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.secret_accessor,
    google_project_iam_member.network_user,
    google_secret_manager_secret_version.neo4j_uri,
    google_secret_manager_secret_version.api_key_seed,
  ]
}

# Public access only while human sign-in is disabled. With ADR-0012 enabled the
# API is private: browsers never call it directly, the UI server proxies every
# request with the human's IAP assertion and its own service-account ID token.
moved {
  from = google_cloud_run_v2_service_iam_member.api_public
  to   = google_cloud_run_v2_service_iam_member.api_public[0]
}

resource "google_cloud_run_v2_service_iam_member" "api_public" {
  count = var.app_iap_enabled ? 0 : 1

  name     = google_cloud_run_v2_service.api.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# Least-privilege machine callers of the private API.
resource "google_cloud_run_v2_service_iam_member" "api_ui_invoker" {
  count = var.app_iap_enabled ? 1 : 0

  name     = google_cloud_run_v2_service.api.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${one(google_service_account.ui[*].email)}"
}

# The API-key check Job runs as the API's own runtime identity.
resource "google_cloud_run_v2_service_iam_member" "api_check_invoker" {
  count = var.app_iap_enabled ? 1 : 0

  name     = google_cloud_run_v2_service.api.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"
}

# The deploy identity runs smoke/E2E against staging and mints an ID token.
resource "google_cloud_run_v2_service_iam_member" "api_ci_invoker" {
  count = var.app_iap_enabled && var.deploy_service_account_email != "" ? 1 : 0

  name     = google_cloud_run_v2_service.api.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${var.deploy_service_account_email}"
}

# The E2E job authenticates as the vendor-key reader to fetch the S2 key.
resource "google_cloud_run_v2_service_iam_member" "api_ci_vendor_keys_invoker" {
  count = var.app_iap_enabled ? 1 : 0

  name     = google_cloud_run_v2_service.api.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.ci_vendor_keys.email}"
}

# =============================================================================
# KGIS ledger bucket — durable shadow ledger/evidence for the ingest Job
# =============================================================================
# The KGIS shadow ledger and evidence registry are SQLite files. Cloud Run gives
# each revision a private, ephemeral filesystem, so staging held them in
# /tmp/kgis-shadow and lost them on scale-in (nightly-pipeline design P0-2).
# This bucket is mounted into the ingest Job with a Cloud Run GCS volume
# (gcsfuse) and INGEST_LEDGER_DIR points at a namespaced subdirectory, so the
# ledger survives the Job's instance scaling in.
#
# Created only when var.ingest_ledger_bucket names it: environments that keep
# the job-local /tmp ledger get no bucket and no volume.
# The apply identity must create the ledger bucket and set its IAM; it lacked
# storage.buckets.create, so the first apply of #123 failed (2026-10-10).
# Granted through the reviewed plan/apply path (ADR-0007: no hand-run IAM),
# like deploy_service_account_admin; owner-approved 2026-10-11.
resource "google_project_iam_member" "deploy_storage_admin" {
  count = (
    var.deploy_service_account_email != ""
    && (var.ingest_ledger_bucket != "" || var.experiment_bucket != "")
    ? 1 : 0
  )
  project = var.project_id
  role    = "roles/storage.admin"
  member  = "serviceAccount:${var.deploy_service_account_email}"

  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket" "ledger" {
  count = var.ingest_ledger_bucket != "" ? 1 : 0

  name                        = var.ingest_ledger_bucket
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = true
  }

  # Keep the live object; delete superseded (noncurrent) generations after 30
  # days. The ledger is written in place, so an operator recovering a corrupted
  # write has a month of generations to fall back to.
  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 30
    }
    action {
      type = "Delete"
    }
  }

  # After the storage grant above; IAM can lag on the first apply, and
  # re-running the Terraform workflow then succeeds (infra/README.md).
  depends_on = [
    google_project_service.apis,
    google_project_iam_member.deploy_storage_admin,
  ]
}

# The ingest Job's runtime SA writes the ledger, so it gets object admin on THIS
# bucket only — never a project-wide storage role.
resource "google_storage_bucket_iam_member" "ingest_ledger" {
  count = var.ingest_ledger_bucket != "" ? 1 : 0

  bucket = google_storage_bucket.ledger[0].name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"

  depends_on = [google_project_service.apis]
}

# =============================================================================
# Cloud Run Job — Ingestion (long-running paper ingestion)
# =============================================================================
resource "google_cloud_run_v2_job" "ingest" {
  provider = google-beta

  name     = "agentic-kg-ingest-${var.env}"
  location = var.region

  # The GCS ledger volume (`gcs` below) is a Cloud Run preview feature, so the
  # Job opts into a preview launch stage. This is an in-place update to the
  # existing Job, not a replacement.
  launch_stage = "BETA"

  template {
    # The durable ledger is single-writer SQLite. One task, no intra-execution
    # parallelism: Cloud Storage FUSE does not provide file locking, so two
    # concurrent tasks sharing the mount would corrupt the ledger (see
    # docs/operations/kgis-kgcs-staging-runbook.md §Durable ledger). This is also
    # enforced in code by the writer lease in migration/ingestion/writer_lease.py.
    parallelism = 1
    task_count  = 1

    template {
      dynamic "volumes" {
        for_each = var.ingest_ledger_bucket != "" ? [1] : []
        content {
          name = "ledger"
          gcs {
            bucket    = var.ingest_ledger_bucket
            read_only = false
          }
        }
      }

      containers {
        image   = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/job:latest"
        command = ["python", "-m", "agentic_kg.job_runner"]

        dynamic "volume_mounts" {
          for_each = var.ingest_ledger_bucket != "" ? [1] : []
          content {
            name       = "ledger"
            mount_path = var.ingest_ledger_mount_path
          }
        }

        resources {
          limits = {
            memory = var.ingest_job_memory
            cpu    = var.ingest_job_cpu
          }
        }

        env {
          name = "NEO4J_URI"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.neo4j_uri.secret_id
              version = "latest"
            }
          }
        }

        env {
          name = "NEO4J_PASSWORD"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.neo4j_password.secret_id
              version = "latest"
            }
          }
        }

        env {
          name = "OPENAI_API_KEY"
          value_source {
            secret_key_ref {
              secret  = "OPENAI_API_KEY"
              version = "latest"
            }
          }
        }

        env {
          name = "ANTHROPIC_API_KEY"
          value_source {
            secret_key_ref {
              secret  = "ANTHROPIC_API_KEY"
              version = "latest"
            }
          }
        }

        dynamic "env" {
          for_each = local.llm_env
          content {
            name  = env.key
            value = env.value
          }
        }

        # Experiment tiers (ADR-0014): the worker mints a run token for the
        # sandbox. The signing secret stays in this identity; the sandbox does
        # not receive it.
        dynamic "env" {
          for_each = local.experiment_tier1_enabled ? [1] : []
          content {
            name  = "EXPERIMENT_BROKER_URL"
            value = local.experiment_broker_url
          }
        }

        dynamic "env" {
          for_each = local.experiment_tier1_enabled ? [1] : []
          content {
            name  = "EXPERIMENT_BROKER_AUDIENCE"
            value = local.experiment_broker_audience
          }
        }

        dynamic "env" {
          for_each = local.experiment_tier1_enabled ? [1] : []
          content {
            name = "EXPERIMENT_BROKER_TOKEN_SECRET"
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.experiment_broker_token[0].secret_id
                version = "latest"
              }
            }
          }
        }

        dynamic "env" {
          for_each = var.experiment_allowed_models != "" ? [1] : []
          content {
            name  = "EXPERIMENT_ALLOWED_MODELS"
            value = var.experiment_allowed_models
          }
        }

        dynamic "env" {
          for_each = local.experiment_tier2_enabled && var.experiment_datasets_bucket != "" ? [1] : []
          content {
            name  = "EXPERIMENT_DATASETS_BUCKET"
            value = var.experiment_datasets_bucket
          }
        }

        dynamic "env" {
          for_each = local.experiment_tier2_enabled && var.experiment_datasets_bucket != "" ? [1] : []
          content {
            name  = "EXPERIMENT_DATASETS_PREFIX"
            value = var.experiment_datasets_prefix
          }
        }

        env {
          name  = "EXPERIMENT_MAX_REQUESTS"
          value = tostring(var.experiment_cap_max_requests)
        }

        env {
          name  = "EXPERIMENT_MAX_INPUT_TOKENS"
          value = tostring(var.experiment_cap_max_input_tokens)
        }

        env {
          name  = "EXPERIMENT_MAX_OUTPUT_TOKENS"
          value = tostring(var.experiment_cap_max_output_tokens)
        }

        env {
          name  = "EXPERIMENT_MAX_USD"
          value = tostring(var.experiment_cap_max_usd)
        }

        env {
          name  = "EXPERIMENT_WALL_CLOCK_SECONDS"
          value = tostring(var.experiment_cap_wall_clock_seconds)
        }

        env {
          name  = "EXPERIMENT_RUN_TOKEN_TTL_SECONDS"
          value = tostring(var.experiment_broker_token_ttl_seconds)
        }

        # Nightly-pipeline P0-4: live Semantic Scholar calls from the Job were
        # unauthenticated and hit the shared anonymous rate-limit pool. The
        # value is added in Secret Manager by the owner (ADR-0007); Terraform
        # declares where the Job reads it from.
        env {
          name = "SEMANTIC_SCHOLAR_API_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.semantic_scholar_api_key.secret_id
              version = "latest"
            }
          }
        }

        # KGIS/KGCS opt-in seam (ADR-0004/ADR-0005, issue #112). These were
        # applied by hand per the staging runbook and were silently dropped by
        # the next deploy; Terraform now owns them.
        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "INGEST_MODE"
            value = "kgis_kgcs"
          }
        }

        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "KGIS_INGESTION_ENABLED"
            value = "1"
          }
        }

        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "KGCS_RESOLUTION_ENABLED"
            value = "1"
          }
        }

        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "KGCS_CANONICAL_NAMESPACE"
            value = var.canonical_namespace
          }
        }

        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "INGEST_LEDGER_DIR"
            value = var.ingest_ledger_dir
          }
        }
      }

      # Direct VPC egress: same private path to Neo4j as the API. ADR-0006. When
      # Tier 1 is on the Job uses the PGA egress subnet instead so the worker's
      # broker calls (usage read + the deploy sandbox-check) stay inside the VPC.
      #
      # `PRIVATE_RANGES_ONLY` (the default) is intentional and sufficient: Cloud
      # Run routes requests to the Private Google Access VIP ranges
      # (199.36.153.4/30 and 199.36.153.8/30) through the VPC when the egress
      # subnet has Private Google Access on, so the broker-host DNS zone plus
      # this PGA subnet are what put the broker call on the VPC path. Do NOT
      # switch this to ALL_TRAFFIC: that would pull the Job's public internet
      # calls (OpenAI, Semantic Scholar, arXiv, PDF hosts, ...) into the VPC and
      # require a Cloud NAT. See the networking best-practices doc, "Example 2:
      # Internal traffic to a Google API".
      vpc_access {
        network_interfaces {
          network    = var.network
          subnetwork = local.worker_egress_subnetwork
        }
        egress = var.neo4j_vpc_egress
      }

      timeout     = "${var.ingest_job_timeout}s"
      max_retries = 0
    }
  }

  # Image and deploy-stamped labels/annotations are owned by the deploy
  # workflows (the Job is re-pointed at the freshly-built image there).
  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.secret_accessor,
    google_project_iam_member.network_user,
    google_secret_manager_secret_version.neo4j_uri,
    google_secret_manager_secret_version.semantic_scholar_api_key_seed,
  ]
}

# IAM — API service account can trigger and poll ingest job (minimum permissions)
resource "google_cloud_run_v2_job_iam_member" "api_can_run_ingest" {
  name     = google_cloud_run_v2_job.ingest.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"
}

# =============================================================================
# Experiment execution — Cloud Run Job backend (ADR-0010)
# =============================================================================
# The EvaluationAgent writes generated scripts and inputs to GCS, invokes this
# Job with the script's gs:// URI, and reads stdout/stderr/metrics back from the
# same prefix. Everything is created only when var.experiment_bucket is set;
# environments that keep the local Docker backend create nothing here.
#
# Isolation model (ADR-0010):
#   * dedicated runtime SA; no secret access, no project roles
#   * bucket-only objectViewer/objectCreator, scoped to a single prefix
#   * a dedicated VPC with ALL_TRAFFIC Direct VPC egress that has no route to
#     the application network and an explicit deny for all internet egress
#   * the only egress allow is the Private Google APIs VIP, so the Job can
#     reach GCS but not Neo4j, the API, or arbitrary hosts
#   * Cloud Run's filesystem is read-only except /tmp; the image runs as a
#     non-root user

resource "google_service_account" "experiment" {
  count = var.experiment_bucket != "" ? 1 : 0

  account_id   = "agentic-kg-experiment-${var.env}"
  display_name = "Agentic KG experiment runner (${var.env})"

  depends_on = [google_project_iam_member.deploy_service_account_admin]
}

resource "google_storage_bucket" "experiments" {
  count = var.experiment_bucket != "" ? 1 : 0

  name                        = var.experiment_bucket
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  lifecycle_rule {
    condition {
      age = 30
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.deploy_storage_admin,
  ]
}

# The runner may create objects and read them back, but only under its own
# experiment prefix. Conditions keep a compromised Job from reading another
# environment's results in the same bucket.
resource "google_storage_bucket_iam_member" "experiment_objects" {
  for_each = var.experiment_bucket != "" ? toset([
    "roles/storage.objectViewer",
    "roles/storage.objectCreator",
  ]) : toset([])

  bucket = google_storage_bucket.experiments[0].name
  role   = each.value
  member = "serviceAccount:${google_service_account.experiment[0].email}"

  condition {
    title = "experiment-prefix-only"
    expression = (
      "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.experiments[0].name}/objects/${var.experiment_gcs_prefix}/\")"
    )
  }
}

# The API writes the script/inputs and reads the outputs. Same prefix scope.
resource "google_storage_bucket_iam_member" "experiment_api_objects" {
  for_each = var.experiment_bucket != "" ? toset([
    "roles/storage.objectViewer",
    "roles/storage.objectCreator",
  ]) : toset([])

  bucket = google_storage_bucket.experiments[0].name
  role   = each.value
  member = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"

  condition {
    title = "experiment-prefix-only"
    expression = (
      "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.experiments[0].name}/objects/${var.experiment_gcs_prefix}/\")"
    )
  }
}

# Curated, read-only datasets for Tier 2 (ADR-0014). The experiment SA may read
# only the datasets prefix. Tiny fixtures are bundled in the image; larger
# subsets live here and are downloaded with the runtime identity.
resource "google_storage_bucket" "experiment_datasets" {
  count = local.experiment_tier2_enabled && var.experiment_datasets_bucket != "" && var.experiment_bucket != "" ? 1 : 0

  name                        = var.experiment_datasets_bucket
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.deploy_storage_admin,
  ]
}

resource "google_storage_bucket_iam_member" "experiment_dataset_reader" {
  count = local.experiment_tier2_enabled && var.experiment_datasets_bucket != "" && var.experiment_bucket != "" ? 1 : 0

  bucket = google_storage_bucket.experiment_datasets[0].name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.experiment[0].email}"

  condition {
    title = "datasets-prefix-only"
    expression = (
      "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.experiment_datasets[0].name}/objects/${var.experiment_datasets_prefix}/\")"
    )
  }
}

resource "google_compute_network" "experiments" {
  count = var.experiment_bucket != "" ? 1 : 0

  name                    = "agentic-kg-experiments-${var.env}"
  auto_create_subnetworks = false

  depends_on = [google_project_service.apis]
}

resource "google_compute_subnetwork" "experiments" {
  count = var.experiment_bucket != "" ? 1 : 0

  name                     = "agentic-kg-experiments-${var.env}"
  ip_cidr_range            = var.experiment_subnet_cidr
  region                   = var.region
  network                  = google_compute_network.experiments[0].id
  private_ip_google_access = true
}

# Direct VPC egress requires the runtime identity to attach to the subnet.
# Scope this to the experiment subnet only, never the project or app network.
resource "google_compute_subnetwork_iam_member" "experiment_network_user" {
  count = var.experiment_bucket != "" ? 1 : 0

  subnetwork = google_compute_subnetwork.experiments[0].id
  region     = var.region
  role       = "roles/compute.networkUser"
  member     = "serviceAccount:${google_service_account.experiment[0].email}"
}

# Google creates a 0.0.0.0/0 route for every VPC and it cannot be deleted, so
# the firewall is the egress control. Deny everything, then allow only the
# Private/Private Google Access VIPs used by the GCS client.
resource "google_compute_firewall" "experiment_deny_internet" {
  count = var.experiment_bucket != "" ? 1 : 0

  name      = "agentic-kg-experiment-deny-internet-${var.env}"
  network   = google_compute_network.experiments[0].name
  direction = "EGRESS"
  priority  = 1000

  deny {
    protocol = "all"
  }

  destination_ranges = ["0.0.0.0/0"]
}

resource "google_compute_firewall" "experiment_allow_google_apis" {
  count = var.experiment_bucket != "" ? 1 : 0

  name      = "agentic-kg-experiment-allow-google-apis-${var.env}"
  network   = google_compute_network.experiments[0].name
  direction = "EGRESS"
  priority  = 100

  allow {
    protocol = "tcp"
    ports    = ["443"]
  }

  # private.googleapis.com and restricted.googleapis.com.
  destination_ranges = ["199.36.153.4/30", "199.36.153.8/30"]
}

# Optional private-service-connect path, kept for a future deployment that
# front-ends the broker with a PSC endpoint. The chosen Tier 1 path (ADR-0014
# amendment) does NOT use this: the Job reaches the broker's *.run.app URL over
# the Private Google Access VIP already allowed above, resolved by the private
# DNS zone below. `experiment_broker_cidr` empty creates no rule; Tier 1 still
# works over PGA. Use this only if a PSC endpoint is introduced.
resource "google_compute_firewall" "experiment_allow_broker" {
  count = var.experiment_bucket != "" && var.experiment_broker_cidr != "" ? 1 : 0

  name      = "agentic-kg-experiment-allow-broker-${var.env}"
  network   = google_compute_network.experiments[0].name
  direction = "EGRESS"
  priority  = 110

  allow {
    protocol = "tcp"
    ports    = ["443"]
  }

  destination_ranges = [var.experiment_broker_cidr]
}

resource "google_cloud_run_v2_job" "experiment" {
  count = var.experiment_bucket != "" ? 1 : 0

  name     = "agentic-kg-experiment-${var.env}"
  location = var.region

  template {
    parallelism = 1
    task_count  = 1

    template {
      service_account = google_service_account.experiment[0].email
      timeout         = "${var.experiment_job_timeout}s"
      max_retries     = 0

      containers {
        image = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/experiment:latest"

        resources {
          limits = {
            memory = var.experiment_job_memory
            cpu    = var.experiment_job_cpu
          }
        }

        env {
          name  = "EXPERIMENT_BUCKET"
          value = var.experiment_bucket
        }

        env {
          name  = "EXPERIMENT_GCS_PREFIX"
          value = var.experiment_gcs_prefix
        }

        # The Job has no internet egress; force the GCS client onto the Private
        # Google APIs VIP that the firewall allow-list permits.
        env {
          name  = "EXPERIMENT_GCS_ENDPOINT"
          value = "https://private.googleapis.com"
        }

        # Tier 1/2 coordinates (ADR-0014). The sandbox receives a per-run token
        # from the worker, never the signing secret or a provider key.
        env {
          name  = "EXPERIMENT_DATASETS_DIR"
          value = "/app/datasets"
        }

        dynamic "env" {
          for_each = local.experiment_tier1_enabled ? [1] : []
          content {
            name  = "EXPERIMENT_BROKER_URL"
            value = local.experiment_broker_url
          }
        }

        dynamic "env" {
          for_each = local.experiment_tier1_enabled ? [1] : []
          content {
            name  = "EXPERIMENT_BROKER_AUDIENCE"
            value = local.experiment_broker_audience
          }
        }

        dynamic "env" {
          for_each = var.experiment_allowed_models != "" ? [1] : []
          content {
            name  = "EXPERIMENT_ALLOWED_MODELS"
            value = var.experiment_allowed_models
          }
        }

        dynamic "env" {
          for_each = local.experiment_tier2_enabled && var.experiment_datasets_bucket != "" ? [1] : []
          content {
            name  = "EXPERIMENT_DATASETS_BUCKET"
            value = var.experiment_datasets_bucket
          }
        }

        dynamic "env" {
          for_each = local.experiment_tier2_enabled && var.experiment_datasets_bucket != "" ? [1] : []
          content {
            name  = "EXPERIMENT_DATASETS_PREFIX"
            value = var.experiment_datasets_prefix
          }
        }

        env {
          name  = "EXPERIMENT_TIER2_TIMEOUT_SECONDS"
          value = tostring(var.experiment_tier2_timeout_seconds)
        }

        env {
          name  = "EXPERIMENT_TIER2_MEMORY"
          value = var.experiment_tier2_memory
        }
      }

      # ALL_TRAFFIC through a dedicated VPC that has no peering to the
      # application network. Combined with the deny rule above, generated code
      # cannot reach Neo4j or arbitrary internet hosts.
      vpc_access {
        network_interfaces {
          network    = google_compute_network.experiments[0].id
          subnetwork = google_compute_subnetwork.experiments[0].id
        }
        egress = "ALL_TRAFFIC"
      }
    }
  }

  # The experiment image is rolled by the deploy workflows, like the other Jobs.
  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_service_account.experiment,
    google_storage_bucket_iam_member.experiment_objects,
    google_compute_subnetwork_iam_member.experiment_network_user,
    google_compute_firewall.experiment_deny_internet,
    google_compute_firewall.experiment_allow_google_apis,
  ]
}

# The API may run this one Job with args/env overrides and poll its execution.
resource "google_cloud_run_v2_job_iam_member" "api_can_run_experiment" {
  count = var.experiment_bucket != "" ? 1 : 0

  name     = google_cloud_run_v2_job.experiment[0].name
  location = var.region
  role     = "roles/run.jobsExecutorWithOverrides"
  member   = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"
}

resource "google_cloud_run_v2_job_iam_member" "api_can_invoke_experiment" {
  count = var.experiment_bucket != "" ? 1 : 0

  name     = google_cloud_run_v2_job.experiment[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"
}

# =============================================================================
# Experiment broker — a dedicated, internal-only Cloud Run service (ADR-0014
# amendment). Same image as the API, only `agentic_kg_api.broker_app:app`
# mounted. The experiment VPC reaches it over Private Google Access; the
# experiment service account is the only invoker, so no other workload (and no
# person) can call it. The provider key and signing secret live on this
# service's identity, not on the user-facing API.
# =============================================================================
resource "google_service_account" "experiment_broker" {
  count = local.experiment_tier1_enabled ? 1 : 0

  account_id   = "agentic-kg-broker-${var.env}"
  display_name = "Agentic KG experiment broker (${var.env})"

  depends_on = [google_project_iam_member.deploy_service_account_admin]
}

# The broker reads the signing secret to verify run tokens, the provider keys to
# forward an allow-listed call, and the Neo4j credential only to write the
# durable ledger. Nothing else.
resource "google_secret_manager_secret_iam_member" "experiment_broker_token_secret" {
  count = local.experiment_tier1_enabled ? 1 : 0

  secret_id = google_secret_manager_secret.experiment_broker_token[0].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.experiment_broker[0].email}"
}

resource "google_secret_manager_secret_iam_member" "experiment_broker_openai" {
  count = local.experiment_tier1_enabled ? 1 : 0

  secret_id = "OPENAI_API_KEY"
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.experiment_broker[0].email}"
}

resource "google_secret_manager_secret_iam_member" "experiment_broker_anthropic" {
  count = local.experiment_tier1_enabled ? 1 : 0

  secret_id = "ANTHROPIC_API_KEY"
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.experiment_broker[0].email}"
}

resource "google_secret_manager_secret_iam_member" "experiment_broker_neo4j_uri" {
  count = local.experiment_tier1_enabled ? 1 : 0

  secret_id = google_secret_manager_secret.neo4j_uri.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.experiment_broker[0].email}"
}

resource "google_secret_manager_secret_iam_member" "experiment_broker_neo4j_password" {
  count = local.experiment_tier1_enabled ? 1 : 0

  secret_id = google_secret_manager_secret.neo4j_password.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.experiment_broker[0].email}"
}

# Direct VPC egress to the private Neo4j for the ledger. Subnet-scoped, never
# project-wide.
resource "google_compute_subnetwork_iam_member" "experiment_broker_network_user" {
  count = local.experiment_tier1_enabled ? 1 : 0

  subnetwork = data.google_compute_subnetwork.neo4j.id
  region     = var.region
  role       = "roles/compute.networkUser"
  member     = "serviceAccount:${google_service_account.experiment_broker[0].email}"
}

resource "google_cloud_run_v2_service" "experiment_broker" {
  count    = local.experiment_tier1_enabled ? 1 : 0
  name     = local.experiment_broker_name
  location = var.region

  # Internal only: reachable from the project's VPC networks (the experiment
  # VPC) through Private Google Access, never from the public internet.
  ingress = "INGRESS_TRAFFIC_INTERNAL_ONLY"

  template {
    service_account = google_service_account.experiment_broker[0].email

    scaling {
      min_instance_count = var.experiment_broker_min_instances
      max_instance_count = var.experiment_broker_max_instances
    }

    vpc_access {
      network_interfaces {
        network    = var.network
        subnetwork = data.google_compute_subnetwork.neo4j.id
      }
      egress = var.neo4j_vpc_egress
    }

    containers {
      image   = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/api:latest"
      command = ["uvicorn"]
      args    = ["agentic_kg_api.broker_app:app", "--host", "0.0.0.0", "--port", "8000"]

      ports {
        container_port = 8000
      }

      resources {
        limits = {
          memory = var.experiment_broker_memory
          cpu    = var.experiment_broker_cpu
        }
      }

      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }

      env {
        name  = "GCP_PROJECT"
        value = var.project_id
      }

      env {
        name  = "GCP_REGION"
        value = var.region
      }

      env {
        name  = "KGCS_CANONICAL_NAMESPACE"
        value = var.canonical_namespace
      }

      # The broker is machine-only: never allow the dev/test caller escape
      # hatch, so every call must present a verifiable Google ID token.
      env {
        name  = "AUTH_MODE"
        value = "iap"
      }

      # The broker verifies the caller's Google ID token against this audience.
      # It is the service's own deterministic URL; the worker and the sandbox
      # present an ID token minted for it.
      env {
        name  = "EXPERIMENT_BROKER_AUDIENCE"
        value = local.experiment_broker_audience
      }

      env {
        name = "EXPERIMENT_BROKER_TOKEN_SECRET"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.experiment_broker_token[0].secret_id
            version = "latest"
          }
        }
      }

      env {
        name  = "EXPERIMENT_BROKER_TOKEN_SECRET_ID"
        value = google_secret_manager_secret.experiment_broker_token[0].secret_id
      }

      dynamic "env" {
        for_each = local.experiment_broker_allowed_callers != "" ? [1] : []
        content {
          name  = "EXPERIMENT_BROKER_ALLOWED_CALLERS"
          value = local.experiment_broker_allowed_callers
        }
      }

      dynamic "env" {
        for_each = var.experiment_allowed_models != "" ? [1] : []
        content {
          name  = "EXPERIMENT_ALLOWED_MODELS"
          value = var.experiment_allowed_models
        }
      }

      env {
        name = "OPENAI_API_KEY"
        value_source {
          secret_key_ref {
            secret  = "OPENAI_API_KEY"
            version = "latest"
          }
        }
      }

      env {
        name = "ANTHROPIC_API_KEY"
        value_source {
          secret_key_ref {
            secret  = "ANTHROPIC_API_KEY"
            version = "latest"
          }
        }
      }

      # The broker calls resolve_reasoning_effort() on every chat, so it must
      # read the same LLM configuration surface as the API and every Job.
      dynamic "env" {
        for_each = local.llm_env
        content {
          name  = env.key
          value = env.value
        }
      }

      env {
        name = "NEO4J_URI"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.neo4j_uri.secret_id
            version = "latest"
          }
        }
      }

      env {
        name = "NEO4J_PASSWORD"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.neo4j_password.secret_id
            version = "latest"
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_secret_manager_secret_version.experiment_broker_token_seed,
    google_secret_manager_secret_iam_member.experiment_broker_token_secret,
    google_secret_manager_secret_iam_member.experiment_broker_openai,
    google_secret_manager_secret_iam_member.experiment_broker_anthropic,
    google_secret_manager_secret_iam_member.experiment_broker_neo4j_uri,
    google_secret_manager_secret_iam_member.experiment_broker_neo4j_password,
    google_compute_subnetwork_iam_member.experiment_broker_network_user,
  ]
}

# Only two machine identities may invoke the broker: the experiment sandbox
# (chat/embed) and the workflow/ingest identity (usage read + deploy probe).
# There is no allUsers member and no IAP: this is a machine-only surface.
resource "google_cloud_run_v2_service_iam_member" "experiment_broker_invoker" {
  count = local.experiment_tier1_enabled && var.experiment_bucket != "" ? 1 : 0

  name     = google_cloud_run_v2_service.experiment_broker[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.experiment[0].email}"
}

# The worker (default compute identity, shared by the API and the ingest Job)
# mints the token and reads the authoritative usage, and the deploy
# `sandbox-check` runs in the ingest Job. It already holds the signing secret;
# the run token is what limits spend.
resource "google_cloud_run_v2_service_iam_member" "experiment_broker_worker_invoker" {
  count = local.experiment_tier1_enabled ? 1 : 0

  name     = google_cloud_run_v2_service.experiment_broker[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"
}

# The experiment VPC already allows the Private Google Access VIPs. Resolve
# *.run.app to that VIP here so the Job reaches the broker without opening a
# public route; IAM (above) is what limits it to this one service.
resource "google_dns_managed_zone" "experiment_run_app" {
  count = local.experiment_tier1_enabled && var.experiment_bucket != "" ? 1 : 0

  name        = "agentic-kg-experiments-run-app-${var.env}"
  dns_name    = "${var.region}.run.app."
  visibility  = "private"
  description = "Resolve *.<region>.run.app to Private Google Access for the experiment VPC (ADR-0014)."

  private_visibility_config {
    networks {
      network_url = google_compute_network.experiments[0].id
    }
  }

  depends_on = [google_project_service.apis]
}

resource "google_dns_record_set" "experiment_run_app" {
  count = local.experiment_tier1_enabled && var.experiment_bucket != "" ? 1 : 0

  name         = "*.${var.region}.run.app."
  managed_zone = google_dns_managed_zone.experiment_run_app[0].name
  type         = "CNAME"
  ttl          = 300
  rrdatas      = ["private.googleapis.com."]
}

# The worker identity (the default compute service account) is *also* a broker
# caller: it mints the run token, reads the authoritative usage, and runs the
# deploy `sandbox-check` -- and all of that runs in the ingest Job on the
# *application* VPC, not the experiment VPC. With the broker's
# `INGRESS_TRAFFIC_INTERNAL_ONLY`, a request that leaves the application VPC
# over Cloud Run's managed egress is refused by the Google Frontend with an
# HTML "404 Page not found" before it reaches a container (the 2026-12-09
# staging deploy failed exactly this way).
#
# Two things are needed on the application side, and the existing state has
# neither: a private DNS entry for the broker hostname, and Private Google
# Access on the subnet the caller egresses from (the shared `default` subnet has
# it off). Rather than import and mutate a shared subnet, give the worker its
# own small egress subnet in the same VPC with Private Google Access on, and run
# the ingest Job there. The zone is scoped to the single broker hostname so the
# rest of the application VPC's *.run.app resolution is unchanged, and everything
# here is gated on Tier 1 and the deterministic run.app URL (an explicit
# `experiment_broker_url`, for example a PSC endpoint, needs no zone).
data "google_compute_network" "app" {
  count = local.experiment_tier1_enabled ? 1 : 0

  name = var.network
}

locals {
  experiment_broker_host = trimsuffix(
    trimprefix(local.experiment_broker_url, "https://"),
    "/",
  )

  # Where the ingest/worker Job sends its VPC traffic: the PGA egress subnet when
  # Tier 1 is on (so it can reach the internal-only broker), otherwise the
  # shared Neo4j subnet exactly as before.
  worker_egress_subnetwork = coalesce(
    one(google_compute_subnetwork.worker_egress[*].id),
    data.google_compute_subnetwork.neo4j.id,
  )
}

# A dedicated Cloud Run egress subnet with Private Google Access, so the worker
# Job can reach the internal-only broker over the Private Google Access VIP.
# The shared `default` subnet has PGA off; this keeps the change scoped and
# reversible. Its CIDR is added to the Neo4j ingress allow below so the Job
# keeps its existing database path.
resource "google_compute_subnetwork" "worker_egress" {
  count = local.experiment_tier1_enabled ? 1 : 0

  name                     = "agentic-kg-worker-egress-${var.env}"
  region                   = var.region
  network                  = data.google_compute_network.app[0].id
  ip_cidr_range            = var.worker_egress_subnet_cidr
  private_ip_google_access = true
}

resource "google_dns_managed_zone" "experiment_broker_app" {
  count = local.experiment_tier1_enabled && var.experiment_bucket != "" && var.experiment_broker_url == "" ? 1 : 0

  name        = "agentic-kg-broker-app-${var.env}"
  dns_name    = "${local.experiment_broker_host}."
  visibility  = "private"
  description = "Resolve the broker host to Private Google Access for the application VPC, where the worker/ingest probe runs (ADR-0014)."

  private_visibility_config {
    networks {
      network_url = data.google_compute_network.app[0].id
    }
  }

  depends_on = [google_project_service.apis]
}

resource "google_dns_record_set" "experiment_broker_app" {
  count = local.experiment_tier1_enabled && var.experiment_bucket != "" && var.experiment_broker_url == "" ? 1 : 0

  name         = "${local.experiment_broker_host}."
  managed_zone = google_dns_managed_zone.experiment_broker_app[0].name
  type         = "A"
  ttl          = 300
  rrdatas      = ["199.36.153.8", "199.36.153.9", "199.36.153.10", "199.36.153.11"]
}

# =============================================================================
# Human sign-in — IAP directly on the UI Cloud Run service (ADR-0012)
# =============================================================================
# IAP is enabled with the provider's first-class `iap_enabled` field on the UI
# service (see below), not the `run.googleapis.com/iap-enabled` annotation:
# Cloud Run API v2 rejects that annotation as a system annotation
# (`Error 400: system annotations are not supported in Cloud Run API v2`).
# `iap_enabled` is beta-only, which is why the UI resource uses google-beta.
#
# Access is scoped to the UI service with the per-service IAP IAM resource.
# The old project-level roles/iap.httpsResourceAccessor grant would also cover
# every future IAP-secured app in the project, so it is deliberately not used.
resource "google_project_service_identity" "iap" {
  provider = google-beta
  count    = var.app_iap_enabled ? 1 : 0

  project = var.project_id
  service = "iap.googleapis.com"

  depends_on = [google_project_service.apis]
}

# ADR-0016: with app_open_sign_in = false the per-email allowlist is used
# exactly as before. With it true the application decides authorisation, so IAP
# admits any authenticated Google account. Google's IAP documentation says
# allAuthenticatedUsers means "anyone who is authenticated with a Google account
# or a service account":
# https://cloud.google.com/iap/docs/managing-access#public_access
resource "google_iap_web_cloud_run_service_iam_member" "iap_web_user" {
  provider = google-beta
  for_each = (
    var.app_iap_enabled && !var.app_open_sign_in
    ? toset(var.app_allowed_members)
    : toset([])
  )

  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.ui.name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = each.value

  depends_on = [
    google_project_service.apis,
    google_project_service_identity.iap,
  ]
}

resource "google_iap_web_cloud_run_service_iam_member" "iap_web_all_authenticated" {
  provider = google-beta
  count    = var.app_iap_enabled && var.app_open_sign_in ? 1 : 0

  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.ui.name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = "allAuthenticatedUsers"

  depends_on = [
    google_project_service.apis,
    google_project_service_identity.iap,
  ]
}

# The UI runtime identity. It is the only caller of the private API besides
# the check Job and CI.
resource "google_service_account" "ui" {
  count = var.app_iap_enabled ? 1 : 0

  account_id   = "agentic-kg-ui-${var.env}"
  display_name = "Agentic KG UI (${var.env})"

  depends_on = [google_project_iam_member.deploy_service_account_admin]
}

# Post-deploy browser-suite identity (T54). The suite runs in GitHub Actions
# with no stored key: the deploy identity signs a short-lived service-account
# JWT for this account (IAP's documented programmatic path), and IAP accepts it
# because the account is an httpsResourceAccessor on the UI service. It is
# deliberately separate from `app_allowed_members`, which is for humans.
resource "google_service_account" "e2e" {
  count = var.app_iap_enabled ? 1 : 0

  account_id   = "agentic-kg-e2e-${var.env}"
  display_name = "Agentic KG post-deploy UI tests (${var.env})"
  description  = "T54: service identity for the automated post-deploy browser suite; IAP access only."

  depends_on = [google_project_iam_member.deploy_service_account_admin]
}

resource "google_iap_web_cloud_run_service_iam_member" "iap_web_e2e" {
  provider = google-beta
  count    = var.app_iap_enabled ? 1 : 0

  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.ui.name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = "serviceAccount:${one(google_service_account.e2e[*].email)}"

  depends_on = [
    google_project_service.apis,
    google_project_service_identity.iap,
  ]
}

# The workflow authenticates as the deploy identity, then calls the IAM
# Credentials API to sign a JWT as the e2e account. `serviceAccountTokenCreator`
# is the documented role for `signJwt`; scoped to this one account, never the
# project.
resource "google_service_account_iam_member" "deployer_acts_as_e2e" {
  count = (
    var.app_iap_enabled && var.deploy_service_account_email != "" ? 1 : 0
  )

  service_account_id = one(google_service_account.e2e[*].name)
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${var.deploy_service_account_email}"
}

# =============================================================================
# Cloud Run — UI service (Next.js)
# =============================================================================
resource "google_cloud_run_v2_service" "ui" {
  # `iap_enabled` is a beta-only field (google-beta >= 6.30). The Cloud Run API
  # v2 rejects the legacy `run.googleapis.com/iap-enabled` annotation.
  provider = google-beta

  name     = local.ui_service_name
  location = var.region

  # IAP is a preview feature, so enabling it requires the BETA launch stage.
  # When IAP is off the service stays on GA, unchanged from before ADR-0012.
  launch_stage = var.app_iap_enabled ? "BETA" : "GA"
  iap_enabled  = var.app_iap_enabled ? true : null

  template {
    # With IAP enabled the UI runs as its own service account so it can be
    # granted run.invoker on the private API and nothing else.
    service_account = one(google_service_account.ui[*].email)

    scaling {
      min_instance_count = var.ui_min_instances
      max_instance_count = var.ui_max_instances
    }

    containers {
      image = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/ui:latest"

      ports {
        container_port = 3000
      }

      resources {
        limits = {
          memory = var.ui_memory
          cpu    = var.ui_cpu
        }
        # Same cold-start and idle-billing posture as the API (see above).
        startup_cpu_boost = true
        cpu_idle          = true
      }

      # The Next.js server is ready when it accepts a TCP connection. Do not use
      # /health here: the UI's /health is a proxy to the API, so it would tie
      # UI readiness to the database.
      startup_probe {
        tcp_socket {
          port = 3000
        }
        initial_delay_seconds = 1
        period_seconds        = 2
        timeout_seconds       = 2
        failure_threshold     = 30
      }

      env {
        name  = "API_URL"
        value = google_cloud_run_v2_service.api.uri
      }

      # Keeps the proxy from injecting the dev X-User-ID header on staging.
      env {
        name  = "AUTH_MODE"
        value = var.app_iap_enabled ? "iap" : "dev"
      }

      env {
        name  = "NODE_ENV"
        value = "production"
      }
    }
  }

  # Image and deploy-stamped labels/annotations are owned by the deploy
  # workflows. The UI declares no secret env; the deploy workflows no longer
  # set one either (the UI reads only API_URL).
  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_cloud_run_v2_service.api,
  ]
}

# Public access only while IAP is disabled.
moved {
  from = google_cloud_run_v2_service_iam_member.ui_public
  to   = google_cloud_run_v2_service_iam_member.ui_public[0]
}

resource "google_cloud_run_v2_service_iam_member" "ui_public" {
  count = var.app_iap_enabled ? 0 : 1

  name     = google_cloud_run_v2_service.ui.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# IAP's own service agent must be allowed to forward the authenticated request
# to the UI container.
resource "google_cloud_run_v2_service_iam_member" "ui_iap_invoker" {
  count = var.app_iap_enabled ? 1 : 0

  name     = google_cloud_run_v2_service.ui.name
  location = var.region
  role     = "roles/run.invoker"
  member   = google_project_service_identity.iap[0].member

  depends_on = [google_project_service_identity.iap]
}

# =============================================================================
# GitHub Actions Secrets (optional - enabled via sync_github_secrets)
# =============================================================================
# These secrets are automatically synced to GitHub Actions so CI can run
# integration tests against the staging environment without manual setup.

# Removed by ADR-0006: STAGING_NEO4J_URI / STAGING_NEO4J_PASSWORD. GitHub
# runners no longer reach Neo4j directly (it is VPC-private), and the
# credential now has a single source of truth in Secret Manager. Any stale
# values should be deleted from the repository settings by the owner.

resource "github_actions_secret" "staging_api_url" {
  count           = var.sync_github_secrets && var.env == "staging" ? 1 : 0
  repository      = var.github_repo
  secret_name     = "STAGING_API_URL"
  plaintext_value = google_cloud_run_v2_service.api.uri
}

# =============================================================================
# Password rotation (ADR-0006)
# =============================================================================
# The rotation job runs INSIDE the VPC (Neo4j is private). The workflow
# stages the new password in NEO4J_PASSWORD_NEXT so it never has to be
# passed to the job through logs or execution metadata; the job reads
# both the current and the next value from Secret Manager.

resource "google_secret_manager_secret" "neo4j_password_next" {
  secret_id = local.neo4j_password_next_secret_id

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

# Cloud Run refuses to create a Job whose env references `<secret>:latest`
# when the secret has no versions. Seed one placeholder version so
# google_cloud_run_v2_job.rotate_password can be created. The value is never
# used: rotate-neo4j-password.yml writes a fresh NEXT version before every
# execution. ignore_changes keeps Terraform from ever touching it again, and
# ABANDON means a destroy never deletes real rotation material.
resource "google_secret_manager_secret_version" "neo4j_password_next_seed" {
  secret          = google_secret_manager_secret.neo4j_password_next.id
  secret_data     = "unset-seed-not-a-password"
  deletion_policy = "ABANDON"

  lifecycle {
    ignore_changes = [secret_data, enabled]
  }
}

# Re-seed (2026-10-10). The pre-ADR-0007 rotation workflow destroyed the newest
# NEO4J_PASSWORD_NEXT version after each run, so `:latest` pointed at a
# DESTROYED version and Cloud Run refused to update the rotation Job. This adds
# one more NON-SECRET placeholder version (the string the Job treats as
# "nothing staged") so `:latest` resolves again. The ADR-0007 workflow (#132)
# leaves a placeholder as the newest version after every run, so this is a
# one-time repair. Same lifecycle guards as the original seed.
resource "google_secret_manager_secret_version" "neo4j_password_next_reseed" {
  secret          = google_secret_manager_secret.neo4j_password_next.id
  secret_data     = "unset-seed-not-a-password"
  deletion_policy = "ABANDON"

  lifecycle {
    ignore_changes = [secret_data, enabled]
  }

  depends_on = [google_secret_manager_secret_version.neo4j_password_next_seed]
}

resource "google_cloud_run_v2_job" "rotate_password" {
  name     = "agentic-kg-rotate-neo4j-${var.env}"
  location = var.region

  template {
    template {
      # Dedicated identity (ADR-0007): the only *workload* allowed to add
      # NEO4J_PASSWORD versions, so the password is generated and stored
      # inside GCP and never transits a GitHub runner. (The apply identity
      # gh-deploy still holds secretmanager.admin; see ADR-0007 §Risks.)
      service_account = google_service_account.neo4j_rotator.email

      containers {
        image = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/job:latest"
        # In-GCP generation lives in its own module (ADR-0007): an image that
        # predates it fails with ModuleNotFoundError before touching Neo4j,
        # instead of running the legacy entrypoint against the placeholder.
        command = ["python", "-m", "agentic_kg.rotate_password_gcp"]

        resources {
          limits = {
            memory = "512Mi"
            cpu    = "1"
          }
        }

        env {
          name = "NEO4J_URI"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.neo4j_uri.secret_id
              version = "latest"
            }
          }
        }

        env {
          name = "NEO4J_PASSWORD"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.neo4j_password.secret_id
              version = "latest"
            }
          }
        }

        env {
          name = "NEO4J_PASSWORD_NEXT"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.neo4j_password_next.secret_id
              version = "latest"
            }
          }
        }

        # Where the job writes what it generates (ADR-0007). Names, not values.
        env {
          name  = "GOOGLE_CLOUD_PROJECT"
          value = var.project_id
        }
        env {
          name  = "NEO4J_PASSWORD_SECRET_ID"
          value = google_secret_manager_secret.neo4j_password.secret_id
        }
        env {
          name  = "NEO4J_PASSWORD_NEXT_SECRET_ID"
          value = google_secret_manager_secret.neo4j_password_next.secret_id
        }
      }

      # Same private path to Neo4j as the other workloads.
      vpc_access {
        network_interfaces {
          network    = var.network
          subnetwork = data.google_compute_subnetwork.neo4j.id
        }
        egress = var.neo4j_vpc_egress
      }

      timeout     = "300s"
      max_retries = 0
    }
  }

  # Image and deploy-stamped labels/annotations are owned by the deploy
  # workflows (the rotation job runs the same `job` image as ingest).
  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.secret_accessor,
    google_project_iam_member.network_user,
    google_secret_manager_secret_version.neo4j_uri,
    google_secret_manager_secret_version.neo4j_password_next_seed,
    google_secret_manager_secret_version.neo4j_password_next_reseed,
    google_secret_manager_secret_iam_member.rotator_accessor,
    google_secret_manager_secret_iam_member.rotator_version_adder,
    google_project_iam_member.rotator_network_user,
  ]
}

# =============================================================================
# ADR-0007: API-key rotation (R-3 C5/AC-6)
# =============================================================================
# Same shape as the Neo4j rotation: the Job generates and stores the key inside
# GCP under a dedicated identity, and a separate in-GCP check Job proves the
# API accepts it. The workflow only executes jobs and manages version metadata.

resource "google_cloud_run_v2_job" "rotate_api_key" {
  name     = "agentic-kg-rotate-api-key-${var.env}"
  location = var.region

  template {
    template {
      # Dedicated identity: the only *workload* allowed to add API_KEY
      # versions. It has no read access, so it cannot see the key it creates
      # or the one it replaces.
      service_account = google_service_account.api_key_rotator.email

      containers {
        image = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/job:latest"
        command = [
          "python", "-m", "agentic_kg.rotate_api_key_gcp",
        ]

        resources {
          limits = {
            memory = "512Mi"
            cpu    = "1"
          }
        }

        env {
          name  = "GOOGLE_CLOUD_PROJECT"
          value = var.project_id
        }
        env {
          name  = "API_KEY_SECRET_ID"
          value = google_secret_manager_secret.api_key.secret_id
        }
      }

      timeout     = "300s"
      max_retries = 0
    }
  }

  # Image and deploy-stamped labels/annotations are owned by the deploy and
  # rotation workflows (the Job runs the same `job` image as ingest).
  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_service_account.api_key_rotator,
    google_secret_manager_secret_iam_member.api_key_rotator_version_adder,
  ]
}

# Broker run-token signing-key rotation (ADR-0014). Same ADR-0007 rule 2 shape
# as API_KEY: a dedicated identity with *only* secretVersionAdder generates and
# stores the key inside GCP. The value never enters state or a workflow.
resource "google_service_account" "broker_token_rotator" {
  count = local.experiment_tier1_enabled ? 1 : 0

  account_id   = "broker-token-rotator-${var.env}"
  display_name = "Experiment broker token rotation (${var.env})"
  description  = "ADR-0014: generates the run-token signing key inside GCP; never exposed."

  depends_on = [google_project_iam_member.deploy_service_account_admin]
}

resource "google_secret_manager_secret_iam_member" "broker_token_rotator_version_adder" {
  count = local.experiment_tier1_enabled ? 1 : 0

  secret_id = google_secret_manager_secret.experiment_broker_token[0].id
  role      = "roles/secretmanager.secretVersionAdder"
  member    = "serviceAccount:${google_service_account.broker_token_rotator[0].email}"
}

resource "google_service_account_iam_member" "deployer_acts_as_broker_token_rotator" {
  count = local.experiment_tier1_enabled && var.deploy_service_account_email != "" ? 1 : 0

  service_account_id = google_service_account.broker_token_rotator[0].name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${var.deploy_service_account_email}"
}

resource "google_cloud_run_v2_job" "rotate_broker_token" {
  count = local.experiment_tier1_enabled ? 1 : 0

  name     = "agentic-kg-rotate-broker-token-${var.env}"
  location = var.region

  template {
    template {
      service_account = google_service_account.broker_token_rotator[0].email

      containers {
        image = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/job:latest"
        command = [
          "python", "-m", "agentic_kg.rotate_broker_token_gcp",
        ]

        resources {
          limits = {
            memory = "512Mi"
            cpu    = "1"
          }
        }

        env {
          name  = "GOOGLE_CLOUD_PROJECT"
          value = var.project_id
        }
        env {
          name  = "EXPERIMENT_BROKER_TOKEN_SECRET_ID"
          value = google_secret_manager_secret.experiment_broker_token[0].secret_id
        }
      }

      timeout     = "300s"
      max_retries = 0
    }
  }

  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
      # rotate-experiment-broker-token.yml re-pins the container on every run
      # with `--command=python --args=-m,agentic_kg.rotate_broker_token_gcp`,
      # so the workflow owns this command/args split. Terraform declares the
      # same entrypoint as one `command` list; without ignoring both, an apply
      # rewrites the split (the 2026-12-09 concurrent apply reset `args`) and a
      # half-applied change can run the module twice. The workflow does not
      # touch `env`, so env stays managed here.
      template[0].template[0].containers[0].command,
      template[0].template[0].containers[0].args,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_service_account.broker_token_rotator,
    google_secret_manager_secret_iam_member.broker_token_rotator_version_adder,
  ]
}

# Effect verification (ADR-0007 rule 5). Runs as the API's runtime identity so
# it can read the secret, reads the key in-process, calls
# GET /api/auth/check, and prints only pass/fail.
resource "google_cloud_run_v2_job" "check_api_key" {
  name     = "agentic-kg-check-api-key-${var.env}"
  location = var.region

  template {
    template {
      service_account = "${data.google_project.current.number}-compute@developer.gserviceaccount.com"

      containers {
        image = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/job:latest"
        command = [
          "python", "-m", "agentic_kg.check_api_key",
        ]

        resources {
          limits = {
            memory = "512Mi"
            cpu    = "1"
          }
        }

        env {
          name  = "API_URL"
          value = google_cloud_run_v2_service.api.uri
        }
        env {
          name  = "GOOGLE_CLOUD_PROJECT"
          value = var.project_id
        }
        env {
          name  = "API_KEY_SECRET_ID"
          value = google_secret_manager_secret.api_key.secret_id
        }
      }

      timeout     = "300s"
      max_retries = 0
    }
  }

  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_cloud_run_v2_service.api,
    google_project_iam_member.secret_accessor,
    google_secret_manager_secret_version.api_key_seed,
  ]
}

# =============================================================================
# LLM model check Job
# =============================================================================
# Runs `agentic-kg llm-check`: one tiny real structured call per configured
# model. deploy-master executes it after rolling the services, and the nightly
# Job runs the same check before ingest, so a retired model fails the
# deploy/run with the provider's message instead of 404-ing for a user. It
# reads the same secrets as the API; it never prints them.
resource "google_cloud_run_v2_job" "llm_check" {
  name     = "agentic-kg-llm-check-${var.env}"
  location = var.region

  template {
    parallelism = 1
    task_count  = 1

    template {
      service_account = "${data.google_project.current.number}-compute@developer.gserviceaccount.com"

      containers {
        image   = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/job:latest"
        command = ["python", "-m", "agentic_kg.cli", "llm-check"]

        resources {
          limits = {
            memory = "512Mi"
            cpu    = "1"
          }
        }

        env {
          name = "OPENAI_API_KEY"
          value_source {
            secret_key_ref {
              secret  = "OPENAI_API_KEY"
              version = "latest"
            }
          }
        }

        env {
          name = "ANTHROPIC_API_KEY"
          value_source {
            secret_key_ref {
              secret  = "ANTHROPIC_API_KEY"
              version = "latest"
            }
          }
        }

        dynamic "env" {
          for_each = local.llm_env
          content {
            name  = env.key
            value = env.value
          }
        }
      }

      # Private ranges go through the VPC; public provider APIs use managed
      # egress, exactly like the ingest Job.
      vpc_access {
        network_interfaces {
          network    = var.network
          subnetwork = data.google_compute_subnetwork.neo4j.id
        }
        egress = var.neo4j_vpc_egress
      }

      timeout     = "300s"
      max_retries = 0
    }
  }

  # Image and deploy-stamped labels/annotations are owned by deploy-master.
  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.secret_accessor,
  ]
}

# =============================================================================
# ADR-0007: narrow identities for secret handling
# =============================================================================
# 1. neo4j_rotator runs the rotation Job. It may read the Neo4j secrets and
#    ADD versions to NEO4J_PASSWORD / NEO4J_PASSWORD_NEXT — nothing else. The
#    API and ingest workloads keep the default compute identity, which can read
#    but not write.
# 2. ci_vendor_keys is what GitHub workflows impersonate to READ the vendor
#    keys (Semantic Scholar, OpenAI) at run time. It replaces the GitHub-secret
#    copies; it can read exactly those two secrets and nothing else, so a PR
#    workflow never holds the deployer's broad roles just to get an API key.
#
# The apply identity (`gh-deploy`) already holds
# roles/resourcemanager.projectIamAdmin, so it can grant ITSELF the one role
# #131 needs through the normal reviewed plan/apply path — no operator runs
# `gcloud projects add-iam-policy-binding` (ADR-0007 rule 4: agents/operators
# never touch IAM by hand). Creating the ADR-0007 service accounts below
# requires roles/iam.serviceAccountAdmin; Terraform grants it here rather than
# assuming a human added it. Empty var (a fresh env with no deploy identity) =>
# no grant. See infra/README.md §Roles the apply identity needs.
resource "google_project_iam_member" "deploy_service_account_admin" {
  count   = var.deploy_service_account_email == "" ? 0 : 1
  project = var.project_id
  role    = "roles/iam.serviceAccountAdmin"
  member  = "serviceAccount:${var.deploy_service_account_email}"

  depends_on = [google_project_service.apis]
}

resource "google_service_account" "neo4j_rotator" {
  account_id   = "neo4j-rotator-${var.env}"
  display_name = "Neo4j password rotation job (${var.env})"
  description  = "ADR-0007: generates the Neo4j password inside GCP and stores it; never exposed."

  # #131's service accounts can only be created once the apply identity holds
  # roles/iam.serviceAccountAdmin, granted by the binding above in this same
  # apply. Order the grant first. IAM propagation can still lag on the very
  # first apply (a 403 creating the account); re-running the Terraform workflow
  # then succeeds — no other manual step. See infra/README.md.
  depends_on = [google_project_iam_member.deploy_service_account_admin]
}

resource "google_secret_manager_secret_iam_member" "rotator_accessor" {
  for_each = {
    uri      = google_secret_manager_secret.neo4j_uri.id
    password = google_secret_manager_secret.neo4j_password.id
    next     = google_secret_manager_secret.neo4j_password_next.id
  }
  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.neo4j_rotator.email}"
}

resource "google_secret_manager_secret_iam_member" "rotator_version_adder" {
  for_each = {
    password = google_secret_manager_secret.neo4j_password.id
    next     = google_secret_manager_secret.neo4j_password_next.id
  }
  secret_id = each.value
  role      = "roles/secretmanager.secretVersionAdder"
  member    = "serviceAccount:${google_service_account.neo4j_rotator.email}"
}

# Direct VPC egress runs as the job's service account (ADR-0006).
resource "google_project_iam_member" "rotator_network_user" {
  project = var.project_id
  role    = "roles/compute.networkUser"
  member  = "serviceAccount:${google_service_account.neo4j_rotator.email}"
}

# The deploy identity must be able to act as the rotator to update/execute
# the Job.
resource "google_service_account_iam_member" "deployer_acts_as_rotator" {
  count              = var.deploy_service_account_email == "" ? 0 : 1
  service_account_id = google_service_account.neo4j_rotator.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${var.deploy_service_account_email}"
}

# API-key rotator (R-3 C5/AC-6). Its ONLY permission is secretVersionAdder on
# API_KEY: it can add the version it generates, and cannot read any version —
# not even the one it just wrote. The check Job runs as the API's identity.
resource "google_service_account" "api_key_rotator" {
  account_id   = "api-key-rotator-${var.env}"
  display_name = "API key rotation job (${var.env})"
  description  = "ADR-0007: generates the API key inside GCP and stores it; never exposed."

  depends_on = [google_project_iam_member.deploy_service_account_admin]
}

resource "google_secret_manager_secret_iam_member" "api_key_rotator_version_adder" {
  secret_id = google_secret_manager_secret.api_key.id
  role      = "roles/secretmanager.secretVersionAdder"
  member    = "serviceAccount:${google_service_account.api_key_rotator.email}"
}

# The deploy identity must be able to update/execute the rotation Job.
resource "google_service_account_iam_member" "deployer_acts_as_api_key_rotator" {
  count              = var.deploy_service_account_email == "" ? 0 : 1
  service_account_id = google_service_account.api_key_rotator.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${var.deploy_service_account_email}"
}

resource "google_service_account" "ci_vendor_keys" {
  account_id   = "gh-ci-vendor-keys-${var.env}"
  display_name = "GitHub CI vendor-key reader (${var.env})"
  description  = "ADR-0007: read-only access to vendor API keys for CI; impersonated via WIF."

  # Same prerequisite as neo4j_rotator: #131 cannot create this account until
  # the apply identity holds roles/iam.serviceAccountAdmin (granted by the
  # binding above through this apply). See infra/README.md for the re-run note.
  depends_on = [google_project_iam_member.deploy_service_account_admin]
}

# The services reference OPENAI_API_KEY with no env suffix; match them.
resource "google_secret_manager_secret_iam_member" "ci_vendor_keys_accessor" {
  for_each = {
    semantic_scholar = google_secret_manager_secret.semantic_scholar_api_key.id
    openai           = "projects/${var.project_id}/secrets/OPENAI_API_KEY"
  }
  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.ci_vendor_keys.email}"
}

resource "google_service_account_iam_member" "ci_vendor_keys_wif" {
  service_account_id = google_service_account.ci_vendor_keys.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/projects/${data.google_project.current.number}/locations/global/workloadIdentityPools/${var.wif_pool_id}/attribute.repository/${var.wif_repository}"
}

# =============================================================================
# Cloud Build Triggers
# =============================================================================
# Triggers for automatic builds on push to master branch.
# Requires GitHub connection to be set up in Cloud Build console first:
# https://console.cloud.google.com/cloud-build/triggers/connect

# API service trigger - builds on changes to packages/api/** or packages/core/**
resource "google_cloudbuild_trigger" "api" {
  count    = var.enable_build_triggers ? 1 : 0
  name     = "agentic-kg-api-${var.env}"
  location = var.region

  github {
    owner = var.github_owner
    name  = var.github_repo

    push {
      branch = var.env == "staging" ? "^master$" : "^release/.*$"
    }
  }

  included_files = [
    "packages/api/**",
    "packages/core/**",
    "docker/Dockerfile.api",
    "cloudbuild.yaml",
  ]

  filename = "cloudbuild.yaml"

  substitutions = {
    _SERVICE = "api"
    _REGION  = var.region
  }

  depends_on = [google_project_service.apis]
}

# UI service trigger - builds on changes to packages/ui/**
resource "google_cloudbuild_trigger" "ui" {
  count    = var.enable_build_triggers ? 1 : 0
  name     = "agentic-kg-ui-${var.env}"
  location = var.region

  github {
    owner = var.github_owner
    name  = var.github_repo

    push {
      branch = var.env == "staging" ? "^master$" : "^release/.*$"
    }
  }

  included_files = [
    "packages/ui/**",
    "docker/Dockerfile.ui",
    "cloudbuild.yaml",
  ]

  filename = "cloudbuild.yaml"

  substitutions = {
    _SERVICE = "ui"
    _REGION  = var.region
  }

  depends_on = [google_project_service.apis]
}

# =============================================================================
# Nightly pipeline (nightly-pipeline P1, ADR-0008)
# =============================================================================
# Cloud Scheduler (02:30 America/New_York) -> Cloud Workflows
# `agentic-kg-nightly-<env>` -> Cloud Run Job `agentic-kg-nightly-<env>`
# (`python -m agentic_kg.pipeline.nightly`). The Job plans tonight's queries,
# runs the configured ingest path in-process, and writes a PipelineRun report
# to the runs bucket and to a (:PipelineRun) Neo4j node. The report contract is
# docs/design/nightly-pipeline-contract.md.
#
# Everything here is gated by var.nightly_enabled (default false; staging sets
# true), so a prod apply without the flag creates nothing.

locals {
  # A dedicated SA is created unless the owner supplies one. Reusing an existing
  # SA (e.g. the compute runtime SA) is the documented fallback when the CI
  # apply principal cannot create service accounts (ADR-0008 §Consequences).
  create_nightly_sa = var.nightly_enabled && var.nightly_service_account_email == ""
  nightly_sa_email = (
    var.nightly_service_account_email != ""
    ? var.nightly_service_account_email
    : "agentic-kg-nightly@${var.project_id}.iam.gserviceaccount.com"
  )
  # The workflow always names this Job; when the stage is disabled the Job does
  # not exist and the `curate` argument is false, so the step is skipped.
  adviser_job_id = var.nightly_enabled && var.nightly_curate_enabled ? google_cloud_run_v2_job.adviser[0].id : ""
  # Same pattern for the scheduled research-progression cycle. The weekly
  # scheduler reuses this Job; the nightly Workflow reaches it after curate.
  research_cycle_job_id = var.nightly_enabled && var.research_cycle_enabled ? google_cloud_run_v2_job.research_cycle[0].id : ""
}

resource "google_service_account" "nightly" {
  count = local.create_nightly_sa ? 1 : 0

  project      = var.project_id
  account_id   = "agentic-kg-nightly"
  display_name = "Agentic KG nightly pipeline"
  description  = "Runtime + OAuth identity for the nightly ingestion pipeline (ADR-0008)."

  depends_on = [google_project_service.apis]
}

# The runs bucket holds one JSON PipelineRun report per execution at
# nightly/<run_id>.json (the contract's GCS object). Uniform access, public
# access prevention, and a 90-day lifecycle: reports are operational history,
# not a system of record.
resource "google_storage_bucket" "runs" {
  count = var.nightly_enabled && var.nightly_runs_bucket != "" ? 1 : 0

  name                        = var.nightly_runs_bucket
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  lifecycle_rule {
    condition {
      age = 90
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.apis]
}

# Least privilege: the nightly SA writes the runs bucket only. The Job also
# mounts the durable ledger bucket (same as the ingest Job), so it gets object
# admin on that bucket too, and never a project-wide storage role.
resource "google_storage_bucket_iam_member" "nightly_runs" {
  count = var.nightly_enabled && var.nightly_runs_bucket != "" ? 1 : 0

  bucket = var.nightly_runs_bucket
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${local.nightly_sa_email}"

  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "nightly_ledger" {
  count = var.nightly_enabled && var.ingest_ledger_bucket != "" ? 1 : 0

  bucket = var.ingest_ledger_bucket
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${local.nightly_sa_email}"

  depends_on = [google_project_service.apis]
}

# The nightly SA reads the same secrets the ingest Job does (Neo4j, OpenAI,
# Anthropic, Semantic Scholar). Project-level, matching the compute SA's grant;
# narrowing to per-secret accessors is a follow-up once the unmanaged secrets
# (OPENAI_API_KEY / ANTHROPIC_API_KEY) are declared here.
resource "google_project_iam_member" "nightly_secret_accessor" {
  count = var.nightly_enabled ? 1 : 0

  project = var.project_id
  role    = "roles/secretmanager.secretAccessor"
  member  = "serviceAccount:${local.nightly_sa_email}"

  depends_on = [google_project_service.apis]
}

# Direct VPC egress to the private Neo4j VM (ADR-0006).
resource "google_project_iam_member" "nightly_network_user" {
  count = var.nightly_enabled ? 1 : 0

  project = var.project_id
  role    = "roles/compute.networkUser"
  member  = "serviceAccount:${local.nightly_sa_email}"

  depends_on = [google_project_service.apis]
}

# ---- Cloud Run Job: nightly orchestrator --------------------------------
resource "google_cloud_run_v2_job" "nightly" {
  provider = google-beta
  count    = var.nightly_enabled ? 1 : 0

  name         = "agentic-kg-nightly-${var.env}"
  location     = var.region
  launch_stage = "BETA"

  template {
    # One task, no parallelism: the nightly Job walks its plan serially, and
    # reuses the single-writer KGIS ledger (parallelism must be 1 for it).
    parallelism = 1
    task_count  = 1

    template {
      service_account = local.nightly_sa_email

      dynamic "volumes" {
        for_each = var.ingest_ledger_bucket != "" ? [1] : []
        content {
          name = "ledger"
          gcs {
            bucket    = var.ingest_ledger_bucket
            read_only = false
          }
        }
      }

      dynamic "volumes" {
        for_each = var.nightly_runs_bucket != "" ? [1] : []
        content {
          name = "runs"
          gcs {
            bucket    = var.nightly_runs_bucket
            read_only = false
          }
        }
      }

      containers {
        image = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/job:latest"

        command = ["python", "-m", "agentic_kg.pipeline.nightly"]

        dynamic "volume_mounts" {
          for_each = var.ingest_ledger_bucket != "" ? [1] : []
          content {
            name       = "ledger"
            mount_path = var.ingest_ledger_mount_path
          }
        }

        dynamic "volume_mounts" {
          for_each = var.nightly_runs_bucket != "" ? [1] : []
          content {
            name       = "runs"
            mount_path = var.nightly_runs_mount_path
          }
        }

        resources {
          limits = {
            memory = var.ingest_job_memory
            cpu    = var.ingest_job_cpu
          }
        }

        # Same secrets as the ingest Job: the nightly path imports and runs the
        # same in-process ingest code.
        env {
          name = "NEO4J_URI"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.neo4j_uri.secret_id
              version = "latest"
            }
          }
        }

        env {
          name = "NEO4J_PASSWORD"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.neo4j_password.secret_id
              version = "latest"
            }
          }
        }

        env {
          name = "OPENAI_API_KEY"
          value_source {
            secret_key_ref {
              secret  = "OPENAI_API_KEY"
              version = "latest"
            }
          }
        }

        env {
          name = "ANTHROPIC_API_KEY"
          value_source {
            secret_key_ref {
              secret  = "ANTHROPIC_API_KEY"
              version = "latest"
            }
          }
        }

        dynamic "env" {
          for_each = local.llm_env
          content {
            name  = env.key
            value = env.value
          }
        }

        env {
          name = "SEMANTIC_SCHOLAR_API_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.semantic_scholar_api_key.secret_id
              version = "latest"
            }
          }
        }

        # KGIS/KGCS opt-in seam, matching the ingest Job (ADR-0004/ADR-0005).
        # The nightly backend is chosen independently of the ingest Job's
        # KGIS/KGCS opt-in: the kgis_kgcs path does not yet select papers from a
        # query (it replays the committed corpus), so nightly growth runs on the
        # query-driven legacy path until live KGIS acquisition lands.
        env {
          name  = "INGEST_MODE"
          value = var.nightly_ingest_mode
        }

        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "KGIS_INGESTION_ENABLED"
            value = "1"
          }
        }

        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "KGCS_RESOLUTION_ENABLED"
            value = "1"
          }
        }

        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "KGCS_CANONICAL_NAMESPACE"
            value = var.canonical_namespace
          }
        }

        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "INGEST_LEDGER_DIR"
            value = var.ingest_ledger_dir
          }
        }

        # Nightly-specific configuration.
        env {
          name  = "NIGHTLY_CATALOG"
          value = var.nightly_catalog_path
        }

        env {
          name  = "NIGHTLY_MAX_PAPERS"
          value = tostring(var.nightly_max_papers)
        }

        env {
          name  = "NIGHTLY_MAX_LLM_USD"
          value = tostring(var.nightly_max_llm_usd)
        }

        env {
          name  = "NIGHTLY_NAMESPACE"
          value = var.canonical_namespace
        }

        env {
          name  = "NIGHTLY_RUNS_DIR"
          value = var.nightly_runs_mount_path
        }

        env {
          name  = "NIGHTLY_RUNS_BUCKET"
          value = var.nightly_runs_bucket
        }

        # The run link in the email points at the UI's Runs page. The UI service
        # owns the URL, so Terraform injects it; no separate variable to drift.
        env {
          name  = "NIGHTLY_UI_BASE_URL"
          value = google_cloud_run_v2_service.ui.uri
        }
      }

      vpc_access {
        network_interfaces {
          network    = var.network
          subnetwork = data.google_compute_subnetwork.neo4j.id
        }
        egress = var.neo4j_vpc_egress
      }

      timeout     = "${var.nightly_timeout}s"
      max_retries = 0
    }
  }

  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.nightly_secret_accessor,
    google_project_iam_member.nightly_network_user,
    google_secret_manager_secret_version.neo4j_uri,
    google_secret_manager_secret_version.semantic_scholar_api_key_seed,
  ]
}

# ---- Cloud Run Job: adviser / review queue (P2) ---------------------------
# Runs after the ingest Job in the same workflow. It reads the run's ledger and
# writes canonical-path ReviewItems; an approval later commits through KGCS from
# the API. Same image, same secrets, same ledger/runs volumes, same SA.
resource "google_cloud_run_v2_job" "adviser" {
  provider = google-beta
  count    = var.nightly_enabled && var.nightly_curate_enabled ? 1 : 0

  name         = "agentic-kg-adviser-${var.env}"
  location     = var.region
  launch_stage = "BETA"

  template {
    parallelism = 1
    task_count  = 1

    template {
      service_account = local.nightly_sa_email

      dynamic "volumes" {
        for_each = var.ingest_ledger_bucket != "" ? [1] : []
        content {
          name = "ledger"
          gcs {
            bucket    = var.ingest_ledger_bucket
            read_only = false
          }
        }
      }

      dynamic "volumes" {
        for_each = var.nightly_runs_bucket != "" ? [1] : []
        content {
          name = "runs"
          gcs {
            bucket    = var.nightly_runs_bucket
            read_only = false
          }
        }
      }

      containers {
        image = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/job:latest"

        command = ["python", "-m", "agentic_kg.pipeline.curate"]

        dynamic "volume_mounts" {
          for_each = var.ingest_ledger_bucket != "" ? [1] : []
          content {
            name       = "ledger"
            mount_path = var.ingest_ledger_mount_path
          }
        }

        dynamic "volume_mounts" {
          for_each = var.nightly_runs_bucket != "" ? [1] : []
          content {
            name       = "runs"
            mount_path = var.nightly_runs_mount_path
          }
        }

        resources {
          limits = {
            memory = var.ingest_job_memory
            cpu    = var.ingest_job_cpu
          }
        }

        env {
          name = "NEO4J_URI"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.neo4j_uri.secret_id
              version = "latest"
            }
          }
        }

        env {
          name = "NEO4J_PASSWORD"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.neo4j_password.secret_id
              version = "latest"
            }
          }
        }

        env {
          name = "OPENAI_API_KEY"
          value_source {
            secret_key_ref {
              secret  = "OPENAI_API_KEY"
              version = "latest"
            }
          }
        }

        env {
          name = "ANTHROPIC_API_KEY"
          value_source {
            secret_key_ref {
              secret  = "ANTHROPIC_API_KEY"
              version = "latest"
            }
          }
        }

        dynamic "env" {
          for_each = local.llm_env
          content {
            name  = env.key
            value = env.value
          }
        }

        env {
          name  = "NIGHTLY_LEDGER_DIR"
          value = var.ingest_ledger_dir
        }

        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "KGIS_INGESTION_ENABLED"
            value = "1"
          }
        }

        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "KGCS_RESOLUTION_ENABLED"
            value = "1"
          }
        }

        env {
          name  = "KGCS_CANONICAL_NAMESPACE"
          value = var.canonical_namespace
        }

        env {
          name  = "NIGHTLY_RUNS_DIR"
          value = var.nightly_runs_mount_path
        }

        env {
          name  = "NIGHTLY_RUNS_BUCKET"
          value = var.nightly_runs_bucket
        }

        env {
          name  = "NIGHTLY_MAX_LLM_USD"
          value = tostring(var.nightly_max_llm_usd)
        }

        env {
          name  = "NIGHTLY_CURATE_MAX_ITEMS"
          value = tostring(var.nightly_curate_max_items)
        }

        # The adviser stage emits the run-finished event for a successful run,
        # so it needs the same UI base the ingest Job uses for the run link.
        env {
          name  = "NIGHTLY_UI_BASE_URL"
          value = google_cloud_run_v2_service.ui.uri
        }
      }

      vpc_access {
        network_interfaces {
          network    = var.network
          subnetwork = data.google_compute_subnetwork.neo4j.id
        }
        egress = var.neo4j_vpc_egress
      }

      timeout     = "${var.nightly_timeout}s"
      max_retries = 0
    }
  }

  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.nightly_secret_accessor,
    google_project_iam_member.nightly_network_user,
    google_secret_manager_secret_version.neo4j_uri,
  ]
}

# The workflow's SA (also both Jobs' runtime SA) may start the adviser Job with
# env overrides and poll the returned operation. roles/run.invoker is not
# enough: it grants only run.routes.invoke on services, not run.jobs.run /
# run.jobs.runWithOverrides on a Job.
resource "google_cloud_run_v2_job_iam_member" "adviser_runner" {
  count = var.nightly_enabled && var.nightly_curate_enabled ? 1 : 0

  name     = google_cloud_run_v2_job.adviser[0].name
  location = var.region
  role     = "roles/run.jobsExecutorWithOverrides"
  member   = "serviceAccount:${local.nightly_sa_email}"
}

# ---- Cloud Run Job: research-progression cycle ---------------------------
# Runs after the adviser stage (nightly Workflow) or from the optional weekly
# Scheduler. It closes finished workflows, re-ranks, and starts up to
# research_cycle_top_k workflows, each stopping at its next human gate. Same
# image, secrets, ledger/runs volumes and SA as the nightly/adviser Jobs.
# Everything is gated by research_cycle_enabled (default false): the owner
# turns the loop on.
resource "google_cloud_run_v2_job" "research_cycle" {
  provider = google-beta
  count    = var.nightly_enabled && var.research_cycle_enabled ? 1 : 0

  name         = "agentic-kg-research-cycle-${var.env}"
  location     = var.region
  launch_stage = "BETA"

  template {
    parallelism = 1
    task_count  = 1

    template {
      service_account = local.nightly_sa_email

      dynamic "volumes" {
        for_each = var.ingest_ledger_bucket != "" ? [1] : []
        content {
          name = "ledger"
          gcs {
            bucket    = var.ingest_ledger_bucket
            read_only = false
          }
        }
      }

      dynamic "volumes" {
        for_each = var.nightly_runs_bucket != "" ? [1] : []
        content {
          name = "runs"
          gcs {
            bucket    = var.nightly_runs_bucket
            read_only = false
          }
        }
      }

      containers {
        image = "${var.region}-docker.pkg.dev/${var.project_id}/agentic-kg/job:latest"

        command = ["python", "-m", "agentic_kg.pipeline.cycle"]

        dynamic "volume_mounts" {
          for_each = var.ingest_ledger_bucket != "" ? [1] : []
          content {
            name       = "ledger"
            mount_path = var.ingest_ledger_mount_path
          }
        }

        dynamic "volume_mounts" {
          for_each = var.nightly_runs_bucket != "" ? [1] : []
          content {
            name       = "runs"
            mount_path = var.nightly_runs_mount_path
          }
        }

        resources {
          limits = {
            memory = var.ingest_job_memory
            cpu    = var.ingest_job_cpu
          }
        }

        env {
          name = "NEO4J_URI"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.neo4j_uri.secret_id
              version = "latest"
            }
          }
        }

        env {
          name = "NEO4J_PASSWORD"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.neo4j_password.secret_id
              version = "latest"
            }
          }
        }

        env {
          name = "OPENAI_API_KEY"
          value_source {
            secret_key_ref {
              secret  = "OPENAI_API_KEY"
              version = "latest"
            }
          }
        }

        env {
          name = "ANTHROPIC_API_KEY"
          value_source {
            secret_key_ref {
              secret  = "ANTHROPIC_API_KEY"
              version = "latest"
            }
          }
        }

        dynamic "env" {
          for_each = local.llm_env
          content {
            name  = env.key
            value = env.value
          }
        }

        dynamic "env" {
          for_each = var.kgis_kgcs_enabled ? [1] : []
          content {
            name  = "KGCS_CANONICAL_NAMESPACE"
            value = var.canonical_namespace
          }
        }

        env {
          name  = "AGENT_GRAPH_SOURCE"
          value = var.agent_graph_source
        }

        env {
          name  = "RESEARCH_CYCLE_ENABLED"
          value = "true"
        }

        env {
          name  = "RESEARCH_CYCLE_TOP_K"
          value = tostring(var.research_cycle_top_k)
        }

        env {
          name  = "RESEARCH_CYCLE_MAX_LLM_USD"
          value = tostring(var.research_cycle_max_llm_usd)
        }

        env {
          name  = "RESEARCH_CYCLE_MAX_EXPERIMENTS"
          value = tostring(var.research_cycle_max_experiments)
        }

        env {
          name  = "RESEARCH_CYCLE_MAX_WALL_SECONDS"
          value = tostring(var.research_cycle_timeout)
        }

        env {
          name  = "NIGHTLY_RUNS_DIR"
          value = var.nightly_runs_mount_path
        }

        env {
          name  = "NIGHTLY_RUNS_BUCKET"
          value = var.nightly_runs_bucket
        }
      }

      vpc_access {
        network_interfaces {
          network    = var.network
          subnetwork = data.google_compute_subnetwork.neo4j.id
        }
        egress = var.neo4j_vpc_egress
      }

      timeout     = "${var.research_cycle_timeout}s"
      max_retries = 0
    }
  }

  lifecycle {
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
      template[0].labels,
      template[0].annotations,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.nightly_secret_accessor,
    google_project_iam_member.nightly_network_user,
    google_secret_manager_secret_version.neo4j_uri,
  ]
}

# The workflow's SA may start the research-cycle Job with env overrides and
# poll the returned operation. roles/run.invoker is not enough: it grants only
# run.routes.invoke on services, not run.jobs.run / run.jobs.runWithOverrides
# on a Job. The project-scoped roles/run.viewer granted to the same SA by
# nightly_run_viewer covers run.operations.get; no extra binding is needed.
resource "google_cloud_run_v2_job_iam_member" "research_cycle_runner" {
  count = var.nightly_enabled && var.research_cycle_enabled ? 1 : 0

  name     = google_cloud_run_v2_job.research_cycle[0].name
  location = var.region
  role     = "roles/run.jobsExecutorWithOverrides"
  member   = "serviceAccount:${local.nightly_sa_email}"
}

# Optional weekly tick: Cloud Scheduler calls jobs:run directly. There is no
# wait/poll layer, but the cycle Job emits the same structured
# ``pipeline_run_completed`` event as the nightly job, so the existing log-based
# alerting covers it. Disabled unless research_cycle_weekly_enabled is true.
resource "google_cloud_scheduler_job" "research_cycle_weekly" {
  count = var.nightly_enabled && var.research_cycle_enabled && var.research_cycle_weekly_enabled ? 1 : 0

  project     = var.project_id
  region      = var.region
  name        = "agentic-kg-research-cycle-weekly-${var.env}"
  description = "Weekly research-progression cycle (Cloud Run Job jobs:run)."
  schedule    = var.research_cycle_weekly_schedule
  time_zone   = "America/New_York"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.research_cycle[0].name}:run"
    headers = {
      "Content-Type" = "application/json"
    }
    body = base64encode(jsonencode({}))
    oauth_token {
      service_account_email = local.nightly_sa_email
    }
  }

  depends_on = [
    google_project_service.apis,
    google_cloud_run_v2_job_iam_member.research_cycle_runner,
  ]
}

# The workflow's SA (also the Job's runtime SA) may start the nightly Job with
# env overrides and poll the returned operation (see adviser_runner above).
resource "google_cloud_run_v2_job_iam_member" "nightly_runner" {
  count = var.nightly_enabled ? 1 : 0

  name     = google_cloud_run_v2_job.nightly[0].name
  location = var.region
  role     = "roles/run.jobsExecutorWithOverrides"
  member   = "serviceAccount:${local.nightly_sa_email}"
}

# Starting a Job returns a project-scoped long-running Operation, and the
# Workflow polls it with `run.operations.get`. That permission is not in
# roles/run.jobsExecutorWithOverrides (or roles/run.invoker), and a job-scoped
# binding cannot grant it because the Operation is not a child of the Job.
# Viewer is read-only and is the only extra grant the Workflow needs.
resource "google_project_iam_member" "nightly_run_viewer" {
  count = var.nightly_enabled ? 1 : 0

  project = var.project_id
  role    = "roles/run.viewer"
  member  = "serviceAccount:${local.nightly_sa_email}"

  depends_on = [google_project_service.apis]
}

# ---- Cloud Workflows: run the Job and wait -------------------------------
resource "google_workflows_workflow" "nightly" {
  count = var.nightly_enabled ? 1 : 0

  project         = var.project_id
  region          = var.region
  name            = "agentic-kg-nightly-${var.env}"
  description     = "Runs the nightly ingestion Job and waits for it (ADR-0008)."
  service_account = local.nightly_sa_email

  # `$${...}` escapes Terraform interpolation so the value stays a Workflows
  # expression; `${...}` is filled in by Terraform.
  source_contents = <<-YAML
    main:
      params: [args]
      steps:
        - init:
            assign:
              # Every argument is optional: the manual GHA run sends only
              # {"trigger":"manual"} and the scheduler sends trigger+curate.
              # Reading a missing key with `args.key` raises KeyError before
              # default() runs, so every read goes through map.get(), which
              # returns null for a missing key (or when args is null/not a
              # map), and default() supplies the fallback.
              - trigger: '$${default(map.get(args, "trigger"), "schedule")}'
              - curate: '$${default(map.get(args, "curate"), ${var.nightly_curate_enabled})}'
              # Workflows has no ternary operator; use if(condition, a, b).
              # The single quotes are required so YAML does not read the
              # commas/quotes as structure.
              - curateFlag: '$${if(curate, "true", "false")}'
              - researchCycle: '$${default(map.get(args, "research_cycle"), ${var.research_cycle_enabled})}'
              - resultOperation: null
              - failure: null
        - runIngest:
            try:
              call: googleapis.run.v2.projects.locations.jobs.run
              args:
                name: ${google_cloud_run_v2_job.nightly[0].id}
                body:
                  overrides:
                    containerOverrides:
                      - env:
                          - name: NIGHTLY_TRIGGER
                            value: $${trigger}
                          # The adviser stage, when enabled, ends the run and
                          # emits the run-finished event. Tell the ingest Job
                          # so it does not emit a second one.
                          - name: NIGHTLY_CURATE_ENABLED
                            value: $${curateFlag}
              result: ingestOperation
            except:
              as: error
              steps:
                - logIngestFailure:
                    call: sys.log
                    args:
                      severity: ERROR
                      text: '$${"pipeline_run_failed " + json.encode_to_string(error)}'
                - failIngest:
                    raise: $${error}
        - rememberIngest:
            assign:
              - resultOperation: $${ingestOperation.name}
            next: pollIngest
        - pollIngest:
            call: googleapis.run.v2.projects.locations.operations.get
            args:
              name: $${ingestOperation.name}
            result: ingestStatus
        - checkIngestDone:
            switch:
              - condition: $${ingestStatus.done != true}
                next: waitIngest
            next: checkIngestResult
        - waitIngest:
            call: sys.sleep
            args:
              seconds: 30
            next: pollIngest
        - checkIngestResult:
            switch:
              - condition: $${ingestStatus.error != null}
                next: ingestFailed
              - condition: $${curate == true}
                next: runAdviser
            next: succeeded
        - ingestFailed:
            assign:
              - failure: $${ingestStatus.error}
            next: failed
        - runAdviser:
            try:
              call: googleapis.run.v2.projects.locations.jobs.run
              args:
                name: ${local.adviser_job_id}
                body:
                  overrides:
                    containerOverrides:
                      - env:
                          - name: NIGHTLY_TRIGGER
                            value: $${trigger}
              result: adviserOperation
            except:
              as: error
              steps:
                - logAdviserFailure:
                    call: sys.log
                    args:
                      severity: ERROR
                      text: '$${"adviser_stage_failed " + json.encode_to_string(error)}'
                - failAdviser:
                    raise: $${error}
        - rememberAdviser:
            assign:
              - resultOperation: $${adviserOperation.name}
            next: pollAdviser
        - pollAdviser:
            call: googleapis.run.v2.projects.locations.operations.get
            args:
              name: $${adviserOperation.name}
            result: adviserStatus
        - checkAdviserDone:
            switch:
              - condition: $${adviserStatus.done != true}
                next: waitAdviser
            next: checkAdviserResult
        - waitAdviser:
            call: sys.sleep
            args:
              seconds: 30
            next: pollAdviser
        - checkAdviserResult:
            switch:
              - condition: $${adviserStatus.error != null}
                next: adviserFailed
              - condition: $${researchCycle == true}
                next: runResearchCycle
            next: succeeded
        - adviserFailed:
            assign:
              - failure: $${adviserStatus.error}
            next: failed
        - runResearchCycle:
            try:
              call: googleapis.run.v2.projects.locations.jobs.run
              args:
                name: ${local.research_cycle_job_id}
                body:
                  overrides:
                    containerOverrides:
                      - env:
                          - name: NIGHTLY_TRIGGER
                            value: $${trigger}
              result: cycleOperation
            except:
              as: error
              steps:
                - logCycleFailure:
                    call: sys.log
                    args:
                      severity: ERROR
                      text: '$${"research_cycle_failed " + json.encode_to_string(error)}'
                - failCycle:
                    raise: $${error}
        - rememberCycle:
            assign:
              - resultOperation: $${cycleOperation.name}
            next: pollCycle
        - pollCycle:
            call: googleapis.run.v2.projects.locations.operations.get
            args:
              name: $${cycleOperation.name}
            result: cycleStatus
        - checkCycleDone:
            switch:
              - condition: $${cycleStatus.done != true}
                next: waitCycle
            next: checkCycleResult
        - waitCycle:
            call: sys.sleep
            args:
              seconds: 30
            next: pollCycle
        - checkCycleResult:
            switch:
              - condition: $${cycleStatus.error != null}
                next: cycleFailed
            next: succeeded
        - cycleFailed:
            assign:
              - failure: $${cycleStatus.error}
            next: failed
        - succeeded:
            return: $${resultOperation}
        - failed:
            raise: $${failure}
  YAML

  depends_on = [google_project_service.apis]
}

# The scheduler (and the manual GHA run) invoke the workflow. The google
# provider has no workflow-scoped IAM resource, so this is a project-level
# binder; workflows.invoker is the only workflow permission the SA holds.
resource "google_project_iam_member" "nightly_workflow_invoker" {
  count = var.nightly_enabled ? 1 : 0

  project = var.project_id
  role    = "roles/workflows.invoker"
  member  = "serviceAccount:${local.nightly_sa_email}"

  depends_on = [google_project_service.apis]
}

# Cloud Scheduler needs to mint an OAuth token for the workflow-invoking SA.
resource "google_service_account_iam_member" "scheduler_token_creator" {
  count = local.create_nightly_sa ? 1 : 0

  service_account_id = google_service_account.nightly[0].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-cloudscheduler.iam.gserviceaccount.com"
}

# ---- Cloud Scheduler: 02:30 America/New_York -----------------------------
resource "google_cloud_scheduler_job" "nightly" {
  count = var.nightly_enabled ? 1 : 0

  project     = var.project_id
  region      = var.region
  name        = "agentic-kg-nightly-${var.env}"
  description = "Trigger the nightly ingestion workflow at 02:30 America/New_York (ADR-0008)."
  schedule    = "30 2 * * *"
  time_zone   = "America/New_York"

  http_target {
    http_method = "POST"
    uri         = "https://workflowexecutions.googleapis.com/v1/projects/${var.project_id}/locations/${var.region}/workflows/${google_workflows_workflow.nightly[0].name}/executions"
    headers = {
      "Content-Type" = "application/json"
    }
    body = base64encode(jsonencode({
      argument = jsonencode({
        trigger = "schedule"
        curate  = var.nightly_curate_enabled
      })
    }))
    oauth_token {
      service_account_email = local.nightly_sa_email
    }
  }

  depends_on = [google_project_service.apis]
}

# ---- Run-finished notifications (ADR-0008 §5) ------------------------------
# The Job writes exactly one bare-JSON stdout line per run, so Cloud Logging
# stores it as jsonPayload. These two log-based policies notify on the
# completed (INFO) and failed (ERROR) events. The documentation templates the
# run summary and the UI run link from labels extracted from that log entry;
# there are no mail credentials in the application (Cloud Monitoring owns the
# channel).
locals {
  nightly_run_alerts = {
    completed = {
      event           = "pipeline_run_completed"
      log_severity    = "INFO"
      policy_severity = null
      display_name    = "Nightly pipeline completed"
      subject         = "Nightly pipeline completed: $${log.extracted_label.run_id}"
    }
    failed = {
      event           = "pipeline_run_failed"
      log_severity    = "ERROR"
      policy_severity = "ERROR"
      display_name    = "Nightly pipeline failed"
      subject         = "Nightly pipeline FAILED: $${log.extracted_label.run_id}"
    }
  }
}

resource "google_monitoring_notification_channel" "nightly_email" {
  count = var.nightly_enabled && var.nightly_notify_enabled ? 1 : 0

  project      = var.project_id
  display_name = "Nightly pipeline email (${var.env})"
  type         = "email"
  labels = {
    email_address = var.notify_email
  }

  depends_on = [google_project_service.apis]
}

resource "google_monitoring_alert_policy" "nightly_run" {
  for_each = var.nightly_enabled && var.nightly_notify_enabled ? local.nightly_run_alerts : {}

  project      = var.project_id
  display_name = "${each.value.display_name} (${var.env})"
  combiner     = "OR"
  enabled      = true
  severity     = each.value.policy_severity

  conditions {
    display_name = each.value.display_name

    condition_matched_log {
      # Cloud Run Jobs report resource.type "cloud_run_job"; the Job's structured
      # line carries the event and its severity.
      filter = "resource.type=\"cloud_run_job\" AND severity=\"${each.value.log_severity}\" AND jsonPayload.event=\"${each.value.event}\""

      label_extractors = {
        run_id               = "EXTRACT(jsonPayload.run_id)"
        status               = "EXTRACT(jsonPayload.status)"
        namespace            = "EXTRACT(jsonPayload.namespace)"
        papers_seen          = "EXTRACT(jsonPayload.papers_seen)"
        papers_new           = "EXTRACT(jsonPayload.papers_new)"
        committed_operations = "EXTRACT(jsonPayload.committed_operations)"
        deferred_candidates  = "EXTRACT(jsonPayload.deferred_candidates)"
        review_queue_size    = "EXTRACT(jsonPayload.review_queue_size)"
        llm_usd              = "EXTRACT(jsonPayload.llm_usd)"
        failure_count        = "EXTRACT(jsonPayload.failure_count)"
        run_url              = "EXTRACT(jsonPayload.run_url)"
      }
    }
  }

  # One run writes one event, so a 5-minute rate limit yields one notification
  # per run; auto-close the incident an hour later.
  alert_strategy {
    notification_rate_limit {
      period = "300s"
    }
    auto_close = "3600s"
  }

  documentation {
    content   = <<-EOT
      ### Nightly pipeline notification (${each.value.display_name})

      - **Run:** `$${log.extracted_label.run_id}`
      - **Status:** `$${log.extracted_label.status}`
      - **Namespace:** `$${log.extracted_label.namespace}`
      - **Papers seen / new:** `$${log.extracted_label.papers_seen}` / `$${log.extracted_label.papers_new}`
      - **Committed / deferred:** `$${log.extracted_label.committed_operations}` / `$${log.extracted_label.deferred_candidates}`
      - **Review queue size:** `$${log.extracted_label.review_queue_size}`
      - **Estimated LLM spend (USD):** `$${log.extracted_label.llm_usd}`
      - **Pipeline failures:** `$${log.extracted_label.failure_count}`

      [Open the run page]($${log.extracted_label.run_url})
    EOT
    mime_type = "text/markdown"
    subject   = each.value.subject
  }

  notification_channels = [
    google_monitoring_notification_channel.nightly_email[0].name,
  ]

  depends_on = [google_project_service.apis]
}

# =============================================================================
# Observability — API latency & health dashboard (latency-check follow-up)
# =============================================================================
# The API's request middleware emits one structured log line per request
# (jsonPayload.event="http_request") with the route template, HTTP status,
# duration_ms and a cold_start flag on the first request an instance serves.
# A log-based distribution metric turns that into route-labelled latency, which
# the dashboard below charts beside Cloud Run's own instance/startup/5xx
# metrics. No new paid service is introduced: Cloud Logging and Cloud
# Monitoring are already enabled, and a user log-based metric is billed only for
# the log volume it indexes (the same request logs already retained).
locals {
  api_latency_metric_id = "agentic_kg_api_request_latency_${var.env}"
}

resource "google_logging_metric" "api_request_latency" {
  project = var.project_id
  name    = local.api_latency_metric_id

  # Only the API's own structured request events, never text logs. The route
  # template is what makes p50/p95 meaningful (parameterised paths collapse to
  # one series). status and cold_start are kept as labels for filtering.
  filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=\"agentic-kg-api-${var.env}\"",
    "jsonPayload.event=\"http_request\"",
  ])

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "ms"

    # One label descriptor per label_extractors entry is required by the
    # Logging API ("Number of label descriptors must match number of label
    # extractors"). The value types mirror the JSON the API logs: route is a
    # string, status an integer, cold_start a boolean.
    labels {
      key         = "route"
      value_type  = "STRING"
      description = "HTTP route template (parameterised paths collapse to one series)"
    }
    labels {
      key         = "status"
      value_type  = "INT64"
      description = "HTTP response status code"
    }
    labels {
      key         = "cold_start"
      value_type  = "BOOL"
      description = "True on the first non-probe request an instance serves"
    }
  }

  value_extractor = "EXTRACT(jsonPayload.duration_ms)"

  bucket_options {
    exponential_buckets {
      num_finite_buckets = 16
      growth_factor      = 2
      scale              = 25
    }
  }

  label_extractors = {
    route      = "EXTRACT(jsonPayload.route)"
    status     = "EXTRACT(jsonPayload.status)"
    cold_start = "EXTRACT(jsonPayload.cold_start)"
  }

  depends_on = [google_project_service.apis]
}

resource "google_monitoring_dashboard" "api_latency" {
  project = var.project_id

  dashboard_json = jsonencode({
    displayName = "Agentic KG API — latency & health (${var.env})"
    mosaicLayout = {
      columns = 12
      tiles = [
        {
          width  = 6
          height = 4
          widget = {
            title = "Request latency p50 by route (ms)"
            xyChart = {
              dataSets = [{
                timeSeriesQuery = {
                  timeSeriesFilter = {
                    filter = "metric.type=\"logging.googleapis.com/user/${local.api_latency_metric_id}\" resource.type=\"cloud_run_revision\""
                    aggregation = {
                      alignmentPeriod    = "60s"
                      perSeriesAligner   = "ALIGN_PERCENTILE_50"
                      crossSeriesReducer = "REDUCE_MEAN"
                      groupByFields      = ["metric.label.route"]
                    }
                  }
                }
                plotType = "LINE"
              }]
              yAxis        = { label = "ms", scale = "LINEAR" }
              chartOptions = { mode = "COLOR" }
            }
          }
        },
        {
          width  = 6
          height = 4
          xPos   = 6
          widget = {
            title = "Request latency p95 by route (ms)"
            xyChart = {
              dataSets = [{
                timeSeriesQuery = {
                  timeSeriesFilter = {
                    filter = "metric.type=\"logging.googleapis.com/user/${local.api_latency_metric_id}\" resource.type=\"cloud_run_revision\""
                    aggregation = {
                      alignmentPeriod    = "60s"
                      perSeriesAligner   = "ALIGN_PERCENTILE_95"
                      crossSeriesReducer = "REDUCE_MEAN"
                      groupByFields      = ["metric.label.route"]
                    }
                  }
                }
                plotType = "LINE"
              }]
              yAxis        = { label = "ms", scale = "LINEAR" }
              chartOptions = { mode = "COLOR" }
            }
          }
        },
        {
          width  = 6
          height = 4
          yPos   = 4
          widget = {
            title = "Instance count (warm instances)"
            xyChart = {
              dataSets = [{
                timeSeriesQuery = {
                  timeSeriesFilter = {
                    filter = "metric.type=\"run.googleapis.com/container/instance_count\" resource.type=\"cloud_run_revision\" resource.label.service_name=\"agentic-kg-api-${var.env}\""
                    aggregation = {
                      alignmentPeriod    = "60s"
                      perSeriesAligner   = "ALIGN_MAX"
                      crossSeriesReducer = "REDUCE_SUM"
                      groupByFields      = ["resource.label.revision_name"]
                    }
                  }
                }
                plotType = "LINE"
              }]
              yAxis        = { label = "instances", scale = "LINEAR" }
              chartOptions = { mode = "COLOR" }
            }
          }
        },
        {
          width  = 6
          height = 4
          xPos   = 6
          yPos   = 4
          widget = {
            title = "Container startup latency p50 (s)"
            xyChart = {
              dataSets = [{
                timeSeriesQuery = {
                  timeSeriesFilter = {
                    filter = "metric.type=\"run.googleapis.com/container/startup_latencies\" resource.type=\"cloud_run_revision\" resource.label.service_name=\"agentic-kg-api-${var.env}\""
                    aggregation = {
                      alignmentPeriod    = "60s"
                      perSeriesAligner   = "ALIGN_PERCENTILE_50"
                      crossSeriesReducer = "REDUCE_MEAN"
                      groupByFields      = ["resource.label.revision_name"]
                    }
                  }
                }
                plotType = "LINE"
              }]
              yAxis        = { label = "s", scale = "LINEAR" }
              chartOptions = { mode = "COLOR" }
            }
          }
        },
        {
          width  = 12
          height = 4
          yPos   = 8
          widget = {
            title = "5xx rate (requests/s)"
            xyChart = {
              dataSets = [{
                timeSeriesQuery = {
                  timeSeriesFilter = {
                    filter = "metric.type=\"run.googleapis.com/request_count\" resource.type=\"cloud_run_revision\" resource.label.service_name=\"agentic-kg-api-${var.env}\" metric.label.response_code_class=\"5xx\""
                    aggregation = {
                      alignmentPeriod    = "60s"
                      perSeriesAligner   = "ALIGN_RATE"
                      crossSeriesReducer = "REDUCE_SUM"
                      groupByFields      = ["resource.label.revision_name"]
                    }
                  }
                }
                plotType = "LINE"
              }]
              yAxis        = { label = "req/s", scale = "LINEAR" }
              chartOptions = { mode = "COLOR" }
            }
          }
        },
      ]
    }
  })

  depends_on = [
    google_project_service.apis,
    google_logging_metric.api_request_latency,
  ]
}
