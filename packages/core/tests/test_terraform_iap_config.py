"""Guard the staging IAP Terraform wiring (ADR-0012).

Terraform's ``plan``/``validate`` in CI catch schema errors, but they run only
for PRs that touch ``infra/**`` and they depend on the remote state. These
offline checks pin the two things the live apply got wrong:

* the UI service enables IAP with the first-class ``iap_enabled`` field, not the
  ``run.googleapis.com/iap-enabled`` annotation that Cloud Run API v2 rejects;
* the allowlist uses the per-service IAP IAM resource, not a project-wide
  ``roles/iap.httpsResourceAccessor`` grant.

They also pin the google-beta minimum to the first release that has both
features (``iap_enabled`` in 6.30, the per-service IAM resource in 6.31).
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_INFRA = _REPO_ROOT / "infra"
_MAIN_TF = _INFRA / "main.tf"
_PROVIDERS_TF = _INFRA / "providers.tf"


def _resource_block(text: str, resource_type: str, name: str) -> str:
    """Return the body of ``resource "<type>" "<name>" { ... }``."""
    header = re.search(
        rf'resource\s+"{re.escape(resource_type)}"\s+"{re.escape(name)}"\s*\{{',
        text,
    )
    assert header is not None, f"resource {resource_type}.{name} not found"

    start = header.end()
    depth = 1
    for index in range(start, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:index]
    raise AssertionError(f"unbalanced braces in resource {resource_type}.{name}")


def test_legacy_iap_annotation_is_gone() -> None:
    """Cloud Run API v2 rejects the system annotation."""
    for path in _INFRA.glob("*.tf"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r'"run\.googleapis\.com/iap-enabled"\s*=', text), (
            f"{path.name} still sets the rejected IAP annotation"
        )


def test_ui_service_enables_iap_with_the_field() -> None:
    block = _resource_block(
        _MAIN_TF.read_text(encoding="utf-8"), "google_cloud_run_v2_service", "ui"
    )
    assert "provider = google-beta" in block
    assert re.search(r"^\s*iap_enabled\s*=", block, re.MULTILINE)
    assert re.search(r'^\s*launch_stage\s*=.*"BETA"', block, re.MULTILINE)


def test_allowlist_is_per_service_not_project_wide() -> None:
    text = _MAIN_TF.read_text(encoding="utf-8")
    assert 'resource "google_iap_web_cloud_run_service_iam_member" "iap_web_user"' in text
    assert 'resource "google_project_iam_member" "iap_web_user"' not in text

    block = _resource_block(text, "google_iap_web_cloud_run_service_iam_member", "iap_web_user")
    assert "cloud_run_service_name = google_cloud_run_v2_service.ui.name" in block
    assert 'role                   = "roles/iap.httpsResourceAccessor"' in block


def _minor_version(constraint: str) -> tuple[int, int]:
    match = re.search(r"~>\s*(\d+)\.(\d+)", constraint)
    assert match is not None, f"cannot parse version constraint {constraint!r}"
    return int(match.group(1)), int(match.group(2))


def test_google_beta_pin_supports_both_iap_features() -> None:
    text = _PROVIDERS_TF.read_text(encoding="utf-8")
    block = re.search(r"google-beta\s*=\s*\{(?P<body>.*?)\}", text, re.DOTALL)
    assert block is not None, "google-beta provider block not found"
    constraint = re.search(r'version\s*=\s*"([^"]+)"', block.group("body"))
    assert constraint is not None
    assert _minor_version(constraint.group(1)) >= (6, 31)


def test_e2e_identity_is_created_and_granted_iap_access_on_the_ui_service() -> None:
    """T54: the automated suite needs a service identity IAP will admit.

    It is a service account (not a member of the human allowlist) with the
    per-service ``httpsResourceAccessor`` role, exactly like a human tester.
    """
    text = _MAIN_TF.read_text(encoding="utf-8")

    sa = _resource_block(text, "google_service_account", "e2e")
    assert 'account_id   = "agentic-kg-e2e-${var.env}"' in sa
    assert "count = var.app_iap_enabled ? 1 : 0" in sa

    grant = _resource_block(
        text, "google_iap_web_cloud_run_service_iam_member", "iap_web_e2e"
    )
    assert "cloud_run_service_name = google_cloud_run_v2_service.ui.name" in grant
    assert 'role                   = "roles/iap.httpsResourceAccessor"' in grant
    assert 'member                 = "serviceAccount:${one(google_service_account.e2e[*].email)}"' in grant


def test_deploy_identity_can_mint_tokens_as_the_e2e_account() -> None:
    """The WIF login is the deploy identity; it signs the short-lived JWT."""
    block = _resource_block(
        _MAIN_TF.read_text(encoding="utf-8"),
        "google_service_account_iam_member",
        "deployer_acts_as_e2e",
    )
    assert "service_account_id = one(google_service_account.e2e[*].name)" in block
    assert 'role               = "roles/iam.serviceAccountTokenCreator"' in block
    assert 'member             = "serviceAccount:${var.deploy_service_account_email}"' in block


def test_open_sign_in_switches_the_grant_to_all_authenticated_users() -> None:
    """ADR-0016: one boolean switches the allowlist mode; both paths exist."""
    text = _MAIN_TF.read_text(encoding="utf-8")

    allowlist = _resource_block(
        text, "google_iap_web_cloud_run_service_iam_member", "iap_web_user"
    )
    assert "!var.app_open_sign_in" in allowlist

    open_grant = _resource_block(
        text,
        "google_iap_web_cloud_run_service_iam_member",
        "iap_web_all_authenticated",
    )
    assert 'member                 = "allAuthenticatedUsers"' in open_grant
    assert 'role                   = "roles/iap.httpsResourceAccessor"' in open_grant
    assert "var.app_iap_enabled && var.app_open_sign_in" in open_grant


def test_staging_keeps_sign_in_closed_until_the_follow_up() -> None:
    """Deployment order (T79 review): sign-in stays closed in this PR.

    The bootstrap env only arrives with a Terraform apply that can take days to
    approve. Deploying code that opens sign-in first would refuse every user.
    Opening sign-in is a separate one-line follow-up after the users exist, so
    this PR's plan destroys no per-email IAP binding.
    """
    staging = (_INFRA / "envs" / "staging.tfvars").read_text(encoding="utf-8")
    assert re.search(r"^app_open_sign_in\s*=\s*false", staging, re.MULTILINE)
    # The per-email list is kept so the follow-up flips one boolean.
    assert re.search(r"^app_allowed_members\s*=", staging, re.MULTILINE)


def test_api_receives_the_bootstrap_sets() -> None:
    text = _MAIN_TF.read_text(encoding="utf-8")
    assert 'name  = "APP_ADMIN_BOOTSTRAP"' in text
    assert 'name  = "APP_BOOTSTRAP_REVIEWERS"' in text
    assert "local.app_bootstrap_reviewer_emails" in text


def test_bootstrap_variables_exist_with_empty_defaults() -> None:
    variables = (_INFRA / "variables.tf").read_text(encoding="utf-8")
    for name in ("app_open_sign_in", "app_admin_bootstrap", "app_bootstrap_reviewers"):
        assert re.search(rf'variable\s+"{name}"', variables), name
    assert re.search(
        r'variable\s+"app_admin_bootstrap".*?default\s*=\s*\[\]',
        variables,
        re.DOTALL,
    )
