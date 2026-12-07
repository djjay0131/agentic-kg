"""Structural assertions for the staging/staging-infra environment split.

Routine staging deploys must not wait on a human, while infrastructure and
secret changes stay gated. ``staging`` is the un-gated (or auto-deploy)
environment; ``staging-infra`` is the one with a required reviewer.

Parses the workflow YAML on disk (no network, no Docker) and pins the complete
environment mapping for **every** workflow file present:

- the privileged workflows run in ``staging-infra``: the Terraform ``apply``
  job and the key/credential rotation workflows
- no other workflow runs in ``staging-infra``
- routine staging workflows stay on ``staging`` and the release deploy stays
  on ``production``
- the Terraform dispatch ``environment`` input remains the *Terraform target*
  (state prefix + tfvars), not the GitHub approval environment

Any workflow, or job within a workflow, that declares an ``environment:`` not
in ``_EXPECTED_ENVIRONMENTS`` fails :func:`test_every_workflow_environment_is_mapped`.
A newly added workflow that writes secrets, changes IAM or applies
infrastructure therefore cannot slip in un-gated without a deliberate edit to
this mapping.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_WORKFLOWS_DIR = Path(__file__).resolve().parents[3] / ".github" / "workflows"

# The complete, pinned mapping: workflow filename -> {job name: environment}.
# ``${{ inputs.environment }}`` is the dynamic manual-deploy target
# (``staging`` or ``dev``), not a privileged environment.
_EXPECTED_ENVIRONMENTS: dict[str, dict[str, str]] = {
    "deploy-branch.yml": {"deploy": "${{ inputs.environment }}"},
    "deploy-master.yml": {
        "deploy-staging": "staging",
        "post-deploy-ui-tests": "staging",
    },
    "deploy-tag.yml": {"deploy-production": "production"},
    "gcp-diagnose.yml": {"diagnose": "staging"},
    "nightly-run.yml": {"run": "staging"},
    "roll-vendor-keys.yml": {"roll": "staging-infra"},
    "rotate-api-key.yml": {"rotate": "staging-infra"},
    "rotate-experiment-broker-token.yml": {"rotate": "staging-infra"},
    "rotate-neo4j-password.yml": {"rotate": "staging-infra"},
    "terraform.yml": {"apply": "staging-infra"},
    "ui-tests.yml": {"ui-tests": "staging"},
}

_PRIVILEGED = {
    "terraform.yml": ("apply",),
    "roll-vendor-keys.yml": ("roll",),
    "rotate-api-key.yml": ("rotate",),
    "rotate-neo4j-password.yml": ("rotate",),
    "rotate-experiment-broker-token.yml": ("rotate",),
}


def _load(name: str) -> dict:
    return yaml.safe_load((_WORKFLOWS_DIR / name).read_text(encoding="utf-8"))


def _all_workflows() -> list[Path]:
    return sorted(
        {*_WORKFLOWS_DIR.glob("*.yml"), *_WORKFLOWS_DIR.glob("*.yaml")}
    )


def _triggers(workflow: dict) -> dict:
    # ruff: noqa: E712 — YAML parses the bare ``on:`` key as True
    return workflow.get("on") or workflow.get(True)


def _environment_name(job: dict) -> str | None:
    environment = job.get("environment")
    if isinstance(environment, dict):
        return environment.get("name")
    return environment


def _job_environments(workflow: dict) -> dict[str, str | None]:
    return {
        name: _environment_name(job) for name, job in workflow["jobs"].items()
    }


def _declared_environments() -> dict[str, dict[str, str]]:
    """Every workflow file present -> {job: environment} for declared envs."""
    declared: dict[str, dict[str, str]] = {}
    for path in _all_workflows():
        jobs = {
            name: value
            for name, value in _job_environments(_load(path.name)).items()
            if value is not None
        }
        if jobs:
            declared[path.name] = jobs
    return declared


def _jobs_using(environment: str) -> dict[str, list[str]]:
    """Map workflow filename -> job names that declare ``environment``."""
    users: dict[str, list[str]] = {}
    for path in _all_workflows():
        jobs = [
            name
            for name, value in _job_environments(_load(path.name)).items()
            if value == environment
        ]
        if jobs:
            users[path.name] = jobs
    return users


def test_every_workflow_environment_is_mapped() -> None:
    """Pin the environment of every workflow file present.

    This is the guardrail: a *new* workflow (or a new job) that declares an
    ``environment:`` absent from ``_EXPECTED_ENVIRONMENTS`` fails here, so a
    workflow that writes secrets, changes IAM or applies infrastructure cannot
    land un-gated by accident.
    """
    assert _declared_environments() == _EXPECTED_ENVIRONMENTS


@pytest.mark.parametrize(
    ("workflow_name", "job_name"),
    [(name, job) for name, jobs in _PRIVILEGED.items() for job in jobs],
)
def test_privileged_job_runs_in_staging_infra(
    workflow_name: str, job_name: str
) -> None:
    workflow = _load(workflow_name)
    assert _environment_name(workflow["jobs"][job_name]) == "staging-infra"


def test_only_privileged_workflows_use_staging_infra() -> None:
    expected = {name: list(jobs) for name, jobs in _PRIVILEGED.items()}
    assert _jobs_using("staging-infra") == expected


def test_terraform_plan_is_not_gated() -> None:
    """A PR plan is read-only; only ``apply`` needs the reviewer."""
    assert _environment_name(_load("terraform.yml")["jobs"]["plan"]) is None


def test_terraform_dispatch_input_stays_the_target_environment() -> None:
    """The ``environment`` input selects the state prefix and var-file. It must
    stay ``staging``; the approval comes from the job's ``staging-infra``
    environment, not from this input."""
    workflow = _load("terraform.yml")
    dispatch = _triggers(workflow)["workflow_dispatch"]
    environment_input = dispatch["inputs"]["environment"]
    assert environment_input["options"] == ["staging"]
    assert environment_input["default"] == "staging"
    assert workflow["env"]["TF_ENV"] == (
        "${{ github.event.inputs.environment || 'staging' }}"
    )


def test_routine_staging_workflows_stay_on_staging() -> None:
    assert _environment_name(_load("deploy-master.yml")["jobs"]["deploy-staging"]) == (
        "staging"
    )
    assert _environment_name(
        _load("deploy-master.yml")["jobs"]["post-deploy-ui-tests"]
    ) == "staging"
    assert _environment_name(_load("nightly-run.yml")["jobs"]["run"]) == "staging"
    assert _environment_name(_load("gcp-diagnose.yml")["jobs"]["diagnose"]) == "staging"
    assert _environment_name(_load("ui-tests.yml")["jobs"]["ui-tests"]) == "staging"


def test_deploy_branch_stays_on_the_selected_environment() -> None:
    workflow = _load("deploy-branch.yml")
    assert _environment_name(workflow["jobs"]["deploy"]) == (
        "${{ inputs.environment }}"
    )
    options = _triggers(workflow)["workflow_dispatch"]["inputs"]["environment"]["options"]
    assert "staging" in options
    assert "staging-infra" not in options


def test_release_deploy_stays_on_production() -> None:
    assert _environment_name(
        _load("deploy-tag.yml")["jobs"]["deploy-production"]
    ) == "production"
