"""Guard rotation-owned attributes against being reverted by an apply.

The rotation workflows mutate live resources at run time while Terraform still
declares the same resources. Without ``lifecycle.ignore_changes`` on exactly the
attributes a workflow owns, the next apply races the workflow and reverts them.
On 2026-12-09 a staging apply ran at the same time as a broker-token rotation and
cleared the broker secret's ``previous`` version alias and reset the rotate Job's
container ``args``.

These tests parse ``infra/main.tf``; they do not call Terraform or GCP.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MAIN_TF = _REPO_ROOT / "infra" / "main.tf"


def _resource_block(text: str, resource_type: str, name: str) -> str:
    """Return the body of ``resource "<type>" "<name>" { ... }``.

    Skips double-quoted strings so ``${...}`` interpolations do not move the
    brace depth.
    """
    header = re.search(
        rf'resource\s+"{re.escape(resource_type)}"\s+"{re.escape(name)}"\s*\{{',
        text,
    )
    assert header is not None, f"resource {resource_type}.{name} not found"

    index = header.end()
    depth = 1
    while index < len(text):
        char = text[index]
        if char == '"':
            index += 1
            while index < len(text):
                if text[index] == "\\":
                    index += 2
                    continue
                if text[index] == '"':
                    index += 1
                    break
                index += 1
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[header.end() : index]
        index += 1
    raise AssertionError(f"unbalanced braces in resource {resource_type}.{name}")


def test_broker_secret_ignores_the_rotation_owned_version_alias() -> None:
    """The rotation workflow points `previous` at the superseded key."""
    block = _resource_block(
        _MAIN_TF.read_text(encoding="utf-8"),
        "google_secret_manager_secret",
        "experiment_broker_token",
    )
    assert re.search(
        r"ignore_changes\s*=\s*\[[^\]]*version_aliases",
        block,
        re.DOTALL,
    ), "the broker secret must ignore rotation-owned version_aliases"


def test_broker_rotate_job_ignores_the_rotation_owned_command_and_args() -> None:
    """The rotation workflow re-pins `--command`/`--args` on every run."""
    block = _resource_block(
        _MAIN_TF.read_text(encoding="utf-8"),
        "google_cloud_run_v2_job",
        "rotate_broker_token",
    )
    # The indexed paths appear only in the ignore_changes list; the config
    # declares `command = [...]` without the indexes.
    for attribute in (
        "template[0].template[0].containers[0].command,",
        "template[0].template[0].containers[0].args,",
    ):
        assert attribute in block, f"rotate_broker_token must ignore {attribute}"
