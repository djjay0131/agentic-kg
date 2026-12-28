"""Structural tests for the experiment execution isolation (ADR-0009).

These parse the committed Terraform and Docker files; they do not call GCP.
The assertions pin the isolation properties the runbook promises: a dedicated
VPC with ALL_TRAFFIC egress and no path to Neo4j, an egress deny for the
internet with only the Private Google APIs VIP allowed, prefix-scoped GCS IAM,
and a non-root minimal image.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MAIN_TF = _REPO_ROOT / "infra" / "main.tf"
_STAGING_TFVARS = _REPO_ROOT / "infra" / "envs" / "staging.tfvars"
_DOCKERFILE = _REPO_ROOT / "docker" / "Dockerfile.experiment"
_BUILD_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "build-images.yml"


@pytest.fixture(scope="module")
def main_tf() -> str:
    return _MAIN_TF.read_text(encoding="utf-8")


class TestExperimentTerraform:
    def test_staging_uses_cloudrun_job_and_named_bucket(self):
        staging = _STAGING_TFVARS.read_text(encoding="utf-8")
        assert 'experiment_backend     = "cloudrun_job"' in staging
        assert 'experiment_bucket      = "vt-gcp-00042-agentic-kg-experiments"' in staging

    def test_job_uses_all_traffic_on_dedicated_network(self, main_tf):
        block = main_tf.split('resource "google_cloud_run_v2_job" "experiment"', 1)[1]
        block = block.split("# The API may run this one Job", 1)[0]
        assert 'egress = "ALL_TRAFFIC"' in block
        assert "google_compute_network.experiments[0]" in block
        assert "google_compute_subnetwork.experiments[0]" in block
        assert "var.network" not in block
        assert "NEO4J" not in block

    def test_internet_is_denied_and_only_private_google_apis_allowed(self, main_tf):
        deny = main_tf.split(
            'resource "google_compute_firewall" "experiment_deny_internet"', 1
        )[1].split("}\n\nresource", 1)[0]
        assert 'direction = "EGRESS"' in deny
        assert 'destination_ranges = ["0.0.0.0/0"]' in deny
        assert "deny {" in deny

        allow = main_tf.split(
            'resource "google_compute_firewall" "experiment_allow_google_apis"', 1
        )[1].split("}\n\nresource", 1)[0]
        assert "199.36.153.4/30" in allow
        assert "199.36.153.8/30" in allow

    def test_bucket_iam_is_prefix_scoped(self, main_tf):
        for resource in (
            'resource "google_storage_bucket_iam_member" "experiment_objects"',
            'resource "google_storage_bucket_iam_member" "experiment_api_objects"',
        ):
            block = main_tf.split(resource, 1)[1].split("}\n\n", 1)[0]
            assert "roles/storage.objectViewer" in block
            assert "roles/storage.objectCreator" in block
            assert "experiment-prefix-only" in block
            assert "resource.name.startsWith" in block

    def test_job_is_invoked_with_job_scoped_roles(self, main_tf):
        assert (
            'role     = "roles/run.jobsExecutorWithOverrides"' in main_tf
        )
        assert 'role     = "roles/run.invoker"' in main_tf
        assert (
            'resource "google_cloud_run_v2_job_iam_member" "api_can_run_experiment"'
            in main_tf
        )

    def test_experiment_sa_has_no_project_level_iam(self, main_tf):
        for block in main_tf.split('resource "google_project_iam_member"')[1:]:
            block = block.split("\n}\n", 1)[0]
            assert "google_service_account.experiment" not in block

    def test_network_user_is_subnet_scoped(self, main_tf):
        block = main_tf.split(
            'resource "google_compute_subnetwork_iam_member" "experiment_network_user"',
            1,
        )[1].split("\n}\n", 1)[0]
        assert 'role       = "roles/compute.networkUser"' in block
        assert "google_compute_subnetwork.experiments[0].id" in block


class TestExperimentImage:
    def test_image_is_minimal_and_non_root(self):
        dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
        assert "USER experiment" in dockerfile
        assert "numpy" in dockerfile and "scikit-learn" in dockerfile
        # Only the two standalone scripts are copied out of the application
        # package: the runner and the output-contract helper.
        assert "agentic_kg/agents/experiment_io.py" in dockerfile
        assert "ENV PYTHONPATH=/app" in dockerfile
        assert "agentic_kg" not in dockerfile.replace(
            "agentic_kg/agents/experiment_runner.py", ""
        ).replace("agentic_kg/agents/experiment_io.py", "")
        instructions = "\n".join(
            line for line in dockerfile.splitlines() if not line.lstrip().startswith("#")
        )
        assert "neo4j" not in instructions.lower()

    def test_build_workflow_builds_it(self):
        workflow = _BUILD_WORKFLOW.read_text(encoding="utf-8")
        assert "docker/Dockerfile.experiment" in workflow
        assert "experiment_image" in workflow

    def test_build_workflow_parses_services_as_exact_tokens(self):
        """A substring match can silently turn a real build into `false`.

        #171's deploy printed `if [ "false" = "true" ]` for the experiment
        image. The build flags are now exact comma tokens and the parsed set
        is printed, so a skipped build is visible in the log.
        """
        workflow = _BUILD_WORKFLOW.read_text(encoding="utf-8")
        assert 'case ",${SERVICES}," in' in workflow
        assert '*",$1,"*' in workflow
        assert "has_service experiment" in workflow
        assert "::notice::build services=" in workflow
        # The old substring parsers are gone.
        assert "grep -q 'experiment'" not in workflow
        assert "grep -q 'api'" not in workflow

    def test_deploy_master_builds_experiment_when_it_changes(self):
        deploy = (
            _REPO_ROOT / ".github" / "workflows" / "deploy-master.yml"
        ).read_text(encoding="utf-8")
        # Changes to the runner source select the experiment service...
        assert (
            "packages/core/src/agentic_kg/agents/experiment_runner.py" in deploy
        )
        assert "'experiment'" in deploy
        # ...and the build receives it alongside the other services.
        assert "needs.changes.outputs.experiment == 'true'" in deploy
        # The Job is rolled on every deploy, independent of the build flag.
        assert "gcloud run jobs update agentic-kg-experiment-staging" in deploy


def _vpc_access_block(resource: str) -> str:
    """Return the first ``vpc_access { ... }`` block in ``resource``."""
    start = resource.index("vpc_access {")
    depth = 0
    for index in range(start, len(resource)):
        if resource[index] == "{":
            depth += 1
        elif resource[index] == "}":
            depth -= 1
            if depth == 0:
                return resource[start : index + 1]
    raise AssertionError("unbalanced vpc_access block")


class TestBrokerNetworkAndIdentityPath:
    """The concrete Tier 1 path: a dedicated internal broker over PGA (ADR-0014).

    These pin the choice so a later edit cannot silently widen it: the broker is
    a separate internal-only service, only the experiment SA and the worker
    identity may invoke it, the experiment VPC and the application VPC both
    resolve the broker host to the Private Google Access VIP (the worker runs
    the deploy probe from the application VPC), and the tier switches are off by
    default.
    """

    def test_broker_is_a_separate_internal_only_service(self, main_tf):
        block = main_tf.split(
            'resource "google_cloud_run_v2_service" "experiment_broker"', 1
        )[1].split('\n}\n', 1)[0]
        assert 'ingress = "INGRESS_TRAFFIC_INTERNAL_ONLY"' in block
        assert "agentic_kg_api.broker_app:app" in block
        assert "google_service_account.experiment_broker[0].email" in block
        # It reads the signing secret, provider keys and the Neo4j credential
        # for the ledger -- not the API's whole configuration.
        assert "experiment_broker_token[0].secret_id" in block
        assert "OPENAI_API_KEY" in block
        assert "NEO4J_PASSWORD" in block
        # The broker resolves LLM_REASONING_EFFORT like the rest of the LLM
        # surface, so Terraform gives it the same shared llm_env block.
        assert "for_each = local.llm_env" in block

    def test_only_machine_identities_may_invoke_the_broker(self, main_tf):
        sandbox = main_tf.split(
            'resource "google_cloud_run_v2_service_iam_member" "experiment_broker_invoker"',
            1,
        )[1].split('\n}\n', 1)[0]
        assert 'role     = "roles/run.invoker"' in sandbox
        assert "google_service_account.experiment[0].email" in sandbox
        assert "allUsers" not in sandbox

        # The worker identity reads authoritative usage and runs the deploy
        # probe; it already holds the signing secret.
        worker = main_tf.split(
            'resource "google_cloud_run_v2_service_iam_member" "experiment_broker_worker_invoker"',
            1,
        )[1].split('\n}\n', 1)[0]
        assert 'role     = "roles/run.invoker"' in worker
        assert "compute@developer.gserviceaccount.com" in worker

        # Neither invoker grant is public.
        assert "allUsers" not in sandbox and "allUsers" not in worker

    def test_broker_identity_has_no_project_level_iam(self, main_tf):
        for block in main_tf.split('resource "google_project_iam_member"')[1:]:
            block = block.split("\n}\n", 1)[0]
            assert "google_service_account.experiment_broker" not in block

    def test_broker_identity_is_scoped_to_the_one_subnet(self, main_tf):
        block = main_tf.split(
            'resource "google_compute_subnetwork_iam_member" "experiment_broker_network_user"',
            1,
        )[1].split("\n}\n", 1)[0]
        assert 'role       = "roles/compute.networkUser"' in block
        assert "data.google_compute_subnetwork.neo4j.id" in block

    def test_experiment_vpc_resolves_run_app_to_pga(self, main_tf):
        zone = main_tf.split(
            'resource "google_dns_managed_zone" "experiment_run_app"', 1
        )[1].split('\n}\n', 1)[0]
        assert 'dns_name    = "${var.region}.run.app."' in zone
        assert 'visibility  = "private"' in zone
        assert "google_compute_network.experiments[0]" in zone

        record = main_tf.split(
            'resource "google_dns_record_set" "experiment_run_app"', 1
        )[1].split('\n}\n', 1)[0]
        assert 'type         = "CNAME"' in record
        assert '"private.googleapis.com."' in record

    def test_the_network_path_does_not_widen_the_firewall(self, main_tf):
        # The chosen path reuses the existing Private Google Access allow. The
        # optional PSC rule stays empty by default; no 0.0.0.0/0 egress allow.
        allow = main_tf.split(
            'resource "google_compute_firewall" "experiment_allow_google_apis"', 1
        )[1].split("}\n\nresource", 1)[0]
        assert "199.36.153.4/30" in allow
        assert "199.36.153.8/30" in allow
        assert "0.0.0.0/0" not in allow

    def test_worker_vpc_resolves_the_broker_host_to_pga(self, main_tf):
        """The ingest/worker Job runs the deploy probe from the application VPC.

        The broker is internal-only and the application VPC had no private DNS
        for ``*.run.app`` and no Private Google Access, so the probe's request
        left over managed egress and the Google Frontend answered with an HTML
        404. The worker identity is a documented broker caller (it mints the
        token, reads usage and runs ``sandbox-check``), so it needs the same
        Private Google Access path the experiment VPC has, on the application
        network -- without importing and mutating the shared ``default`` subnet.
        """
        zone = main_tf.split(
            'resource "google_dns_managed_zone" "experiment_broker_app"', 1
        )[1].split("\n}\n", 1)[0]
        # Attached to the application network, not just the experiment VPC.
        assert "data.google_compute_network.app[0].id" in zone
        # Scoped to the broker's own hostname (no wildcard).
        assert 'dns_name    = "${local.experiment_broker_host}."' in zone
        assert "*.${var.region}.run.app." not in zone

        record = main_tf.split(
            'resource "google_dns_record_set" "experiment_broker_app"', 1
        )[1].split("\n}\n", 1)[0]
        assert 'type         = "A"' in record
        for vip in (
            "199.36.153.8",
            "199.36.153.9",
            "199.36.153.10",
            "199.36.153.11",
        ):
            assert vip in record

        app_network = main_tf.split(
            'data "google_compute_network" "app"', 1
        )[1].split("\n}\n", 1)[0]
        assert "name = var.network" in app_network

    def test_worker_egress_subnet_has_private_google_access(self, main_tf):
        subnet = main_tf.split(
            'resource "google_compute_subnetwork" "worker_egress"', 1
        )[1].split("\n}\n", 1)[0]
        assert "private_ip_google_access = true" in subnet
        assert "data.google_compute_network.app[0].id" in subnet
        assert "var.worker_egress_subnet_cidr" in subnet

        # The ingest Job must egress from it when Tier 1 is on.
        ingest = main_tf.split(
            'resource "google_cloud_run_v2_job" "ingest"', 1
        )[1].split('\nresource "', 1)[0]
        assert "subnetwork = local.worker_egress_subnetwork" in ingest

        # ...and the new CIDR must still be allowed to reach Neo4j.
        source_ranges = main_tf.split("neo4j_source_ranges =", 1)[1].split(
            "\n\n", 1
        )[0]
        assert "google_compute_subnetwork.worker_egress[0].ip_cidr_range" in (
            source_ranges
        )

        # The fallback keeps today's behaviour when Tier 1 is off.
        worker_local = main_tf.split("worker_egress_subnetwork =", 1)[1].split(
            "\n  )", 1
        )[0]
        assert "data.google_compute_subnetwork.neo4j.id" in worker_local

    def test_worker_egress_cidr_avoids_the_auto_mode_range(self):
        variables = (_REPO_ROOT / "infra" / "variables.tf").read_text(
            encoding="utf-8"
        )
        block = variables.split('variable "worker_egress_subnet_cidr"', 1)[1].split(
            "\n}", 1
        )[0]
        assert 'default     = "10.61.0.0/24"' in block
        # A manual subnet on an auto-mode network must be outside 10.128.0.0/9.
        assert "10.128.0.0/9" in block

    def test_broker_callers_route_the_pga_vip_into_the_vpc(self, main_tf):
        """Every Cloud Run workload that calls the internal-only broker must
        send the Private Google Access VIP (``199.36.153.8/30``) into the VPC.

        This is deliberately *not* an "``ALL_TRAFFIC`` is required" assertion.
        With Direct VPC egress, the default ``private-ranges-only`` already
        routes requests to ``199.36.153.4/30`` and ``199.36.153.8/30`` through
        the VPC when the egress subnet has Private Google Access on (Cloud Run
        networking best practices, "Example 2: Internal traffic to a Google
        API"). So the invariant is the combination: a PGA-enabled egress subnet
        *and* a private DNS name resolving the broker host to a PGA VIP. The
        experiment Job uses ``ALL_TRAFFIC`` for its internet-deny isolation; the
        ingest Job keeps ``private-ranges-only`` so its public internet calls
        stay on managed egress and need no Cloud NAT.
        """
        variables = (_REPO_ROOT / "infra" / "variables.tf").read_text(encoding="utf-8")
        egress_var = variables.split('variable "neo4j_vpc_egress"', 1)[1].split(
            "\n}", 1
        )[0]
        assert 'default     = "PRIVATE_RANGES_ONLY"' in egress_var

        # --- The sandbox Job runs generated Tier 1 scripts that call the broker.
        experiment = main_tf.split(
            'resource "google_cloud_run_v2_job" "experiment"', 1
        )[1].split('\nresource "', 1)[0]
        assert 'egress = "ALL_TRAFFIC"' in _vpc_access_block(experiment)
        experiment_subnet = main_tf.split(
            'resource "google_compute_subnetwork" "experiments"', 1
        )[1].split("\n}\n", 1)[0]
        assert "private_ip_google_access = true" in experiment_subnet

        # --- The ingest Job (worker usage read + deploy sandbox-check) calls it.
        ingest = main_tf.split(
            'resource "google_cloud_run_v2_job" "ingest"', 1
        )[1].split('\nresource "', 1)[0]
        ingest_vpc = _vpc_access_block(ingest)
        assert "egress = var.neo4j_vpc_egress" in ingest_vpc
        # Not ALL_TRAFFIC: that would pull every public internet call into the
        # VPC and require a Cloud NAT, which this change does not add.
        assert 'egress = "ALL_TRAFFIC"' not in ingest_vpc
        assert "subnetwork = local.worker_egress_subnetwork" in ingest_vpc
        worker_subnet = main_tf.split(
            'resource "google_compute_subnetwork" "worker_egress"', 1
        )[1].split("\n}\n", 1)[0]
        assert "private_ip_google_access = true" in worker_subnet

        # --- A private DNS zone on the application network must map the broker
        # host to the PGA VIP; otherwise it resolves to a public address and the
        # request never enters the VPC.
        zone = main_tf.split(
            'resource "google_dns_managed_zone" "experiment_broker_app"', 1
        )[1].split("\n}\n", 1)[0]
        assert "data.google_compute_network.app[0].id" in zone
        record = main_tf.split(
            'resource "google_dns_record_set" "experiment_broker_app"', 1
        )[1].split("\n}\n", 1)[0]
        for vip in (
            "199.36.153.8",
            "199.36.153.9",
            "199.36.153.10",
            "199.36.153.11",
        ):
            assert vip in record

    def test_tier_flags_are_off_by_default(self):
        variables = (_REPO_ROOT / "infra" / "variables.tf").read_text(encoding="utf-8")
        for name in ("experiment_tier1_enabled", "experiment_tier2_enabled"):
            block = variables.split(f'variable "{name}"', 1)[1].split("\n}", 1)[0]
            assert "default     = false" in block

    def test_staging_enables_both_tiers_and_prod_does_not(self):
        # Staging is the environment the owner enables (ADR-0014 amendment,
        # docs/operations/enable-real-experiments-runbook.md). The flags stay
        # default-false, so prod keeps the disabled-by-default behaviour.
        staging = _STAGING_TFVARS.read_text(encoding="utf-8")
        assert "experiment_tier1_enabled   = true" in staging
        assert "experiment_tier2_enabled   = true" in staging
        assert (
            'experiment_datasets_bucket = "vt-gcp-00042-agentic-kg-datasets-staging"'
            in staging
        )
        prod = (_REPO_ROOT / "infra" / "envs" / "prod.tfvars").read_text(
            encoding="utf-8"
        )
        assert "experiment_tier1_enabled" not in prod
        assert "experiment_tier2_enabled" not in prod

    def test_broker_url_is_wired_from_the_service_not_a_hand_set_cidr(self, main_tf):
        assert "local.experiment_broker_url" in main_tf
        # The old placeholder CIDR is no longer the enable switch.
        assert 'count = local.experiment_tier1_enabled ? 1 : 0' in main_tf

    def test_gcp_diagnose_reads_broker_error_and_warning_logs(self):
        text = (
            _REPO_ROOT / ".github" / "workflows" / "gcp-diagnose.yml"
        ).read_text(encoding="utf-8")
        assert "agentic-kg-broker-staging" in text
        assert 'resource.type=\\"cloud_run_revision\\"' in text
        assert "severity=ERROR OR severity=WARNING" in text
        assert "--freshness=24h" in text
        assert 'payload.get("exc_info")' in text
        assert "textPayload" in text
        assert "gcloud secrets versions access" not in text

    def test_ci_runs_the_broker_ledger_integration_test(self):
        text = (
            _REPO_ROOT / ".github" / "workflows" / "integration-tests.yml"
        ).read_text(encoding="utf-8")
        assert "test_experiment_ledger_neo4j.py" in text


class TestBrokerTokenRotation:
    _WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "rotate-experiment-broker-token.yml"

    def test_rotation_accepts_current_plus_previous(self):
        workflow = self._WORKFLOW.read_text(encoding="utf-8")
        # The superseded key stays resolvable through the `previous` alias; the
        # broker reads it. Only the current and previous versions stay enabled.
        # The alias flag is `--update-version-aliases` (not the nonexistent
        # `--update-aliases`, which failed the first real run on 2026-12-09).
        assert "--update-version-aliases" in workflow
        assert "--update-aliases=" not in workflow
        assert "previous" in workflow
        assert 'if [ "$version" = "$TARGET" ]' in workflow
        assert 'if [ -n "$PREVIOUS" ] && [ "$version" = "$PREVIOUS" ]' in workflow

    def test_rotation_reuses_a_key_an_interrupted_run_created(self):
        workflow = self._WORKFLOW.read_text(encoding="utf-8")
        # A re-run after a partial run (key generated, roll never happened) must
        # finish that rotation instead of generating a third key and stranding
        # the key the services still use.
        assert "steps.plan.outputs.interrupted != 'true'" in workflow
        assert "versionAliases.previous" in workflow

    def test_rotation_skips_when_tier_one_is_disabled(self):
        workflow = self._WORKFLOW.read_text(encoding="utf-8")
        assert "steps.enabled.outputs.enabled == 'true'" in workflow
        assert "Tier 1 is not enabled" in workflow

    def test_rotation_never_reads_a_secret_value(self):
        workflow = self._WORKFLOW.read_text(encoding="utf-8")
        # Metadata commands only: list/update labels, add/disable versions.
        assert "versions access" not in workflow
        assert "secrets versions access" not in workflow
        assert "gcloud secrets versions access" not in workflow

    def test_deploy_rolls_the_broker_image_when_it_exists(self):
        deploy = (
            _REPO_ROOT / ".github" / "workflows" / "deploy-master.yml"
        ).read_text(encoding="utf-8")
        assert "Deploy broker service to staging (when Tier 1 is enabled)" in deploy
        # It is the same API image, and it is guarded so a Tier-0 deployment
        # does not require a broker that Terraform has not created.
        assert "agentic-kg-broker-staging" in deploy
        assert "needs.build.outputs.api_image" in deploy
