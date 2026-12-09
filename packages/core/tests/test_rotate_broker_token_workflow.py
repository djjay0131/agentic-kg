"""Structural checks for the broker-token rotation workflow's re-run safety.

Parses ``.github/workflows/rotate-experiment-broker-token.yml`` on disk (no
network, no Docker). The 2026-12-09 run generated a signing-key version inside
GCP and then failed at the alias step with a bad flag, so it never rolled. These
assertions lock in the fixes:

- the alias step uses the real flag ``--update-version-aliases`` (not the
  nonexistent ``--update-aliases``);
- a "Plan" step decides, from version metadata + the ``previous`` alias only,
  whether to generate a key or reuse one an interrupted run already made;
- the rotation Job is skipped when reusing an un-rolled key, so a re-run does not
  strand the key the services are still using;
- the alias points ``previous`` at the key that was live before the run and the
  roll moves the services onto the current key;
- only the current and previous versions are kept enabled;
- no secret value is ever read.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_WORKFLOW = (
    Path(__file__).resolve().parents[3]
    / ".github"
    / "workflows"
    / "rotate-experiment-broker-token.yml"
)


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def text() -> str:
    return _WORKFLOW.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def steps(workflow: dict) -> list[dict]:
    return workflow["jobs"]["rotate"]["steps"]


def _step(steps: list[dict], prefix: str) -> dict:
    hits = [s for s in steps if s.get("name", "").startswith(prefix)]
    assert len(hits) == 1, (prefix, [s.get("name") for s in steps])
    return hits[0]


def test_alias_step_uses_the_real_gcloud_flag(text: str) -> None:
    assert "--update-version-aliases" in text
    assert "--update-aliases=" not in text


def test_plan_step_reads_only_metadata(steps: list[dict]) -> None:
    plan = _step(steps, "Plan the rotation")
    assert plan["id"] == "plan"
    run = plan["run"]
    # Decides from enabled version numbers and the `previous` alias only.
    assert "state=ENABLED" in run
    assert "versionAliases.previous" in run
    # Emits the two facts later steps need, and never a secret value.
    assert "interrupted=" in run
    assert "previous=" in run
    assert "versions access" not in run


def test_reuses_an_unrolled_version_instead_of_generating_another(
    steps: list[dict],
) -> None:
    run = _step(steps, "Plan the rotation")["run"]
    # Consistent state (alias on the second-newest) -> make a new key.
    assert 'INTERRUPTED=false' in run
    assert 'PREVIOUS="$NEWEST"' in run
    # Otherwise a newer, un-rolled version exists -> reuse it, keep the live key.
    assert "INTERRUPTED=true" in run
    assert 'PREVIOUS="$SECOND"' in run
    job = _step(steps, "Run the in-GCP rotation Job")
    assert "steps.plan.outputs.interrupted != 'true'" in job["if"]


def test_previous_alias_points_at_the_pre_run_key(steps: list[dict]) -> None:
    alias = _step(steps, "Point the previous-key alias")
    run = alias["run"]
    assert "steps.plan.outputs.previous" in run
    assert '--update-version-aliases="previous=$PREVIOUS"' in run


def test_keeps_only_current_and_previous_versions(steps: list[dict]) -> None:
    disable = _step(steps, "Disable the superseded secret versions")["run"]
    assert 'if [ "$version" = "$TARGET" ]' in disable
    assert 'if [ -n "$PREVIOUS" ] && [ "$version" = "$PREVIOUS" ]' in disable
    assert "gcloud secrets versions disable" in disable


def test_step_order_is_plan_pin_run_alias_roll_disable(steps: list[dict]) -> None:
    names = [s.get("name", "") for s in steps]

    def at(prefix: str) -> int:
        hits = [i for i, n in enumerate(names) if n.startswith(prefix)]
        assert len(hits) == 1, (prefix, names)
        return hits[0]

    assert (
        at("Plan the rotation")
        < at("Pin the rotation Job")
        < at("Run the in-GCP rotation Job")
        < at("Point the previous-key alias")
        < at("Roll the API")
        < at("Disable the superseded secret versions")
    )


def test_never_reads_a_secret_value(text: str) -> None:
    code = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    assert "versions access" not in code
    assert "::add-mask::" not in code
