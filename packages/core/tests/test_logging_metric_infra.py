"""Structural tests for log-based metrics in the committed Terraform.

No network, no Terraform, no GCP. The Logging API rejects a metric whose
``label_extractors`` and ``metric_descriptor.labels`` disagree: it returned
``Error 400: Number of label descriptors must match number of label
extractors`` for ``google_logging_metric.api_request_latency`` on the
2026-12-07 staging apply. These tests pin that every logging metric in
``infra/`` keeps the two sets identical, and that the latency dashboard only
groups by labels the metric actually declares.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_INFRA_DIR = _REPO_ROOT / "infra"

# LabelDescriptor.ValueType, per the Logging API:
# https://cloud.google.com/logging/docs/reference/v2/rest/v2/projects.metrics
_ALLOWED_LABEL_VALUE_TYPES = {"STRING", "BOOL", "INT64"}


def _matching_brace(text: str, open_index: int) -> int:
    """Return the index of the ``}`` matching the ``{`` at ``open_index``.

    Skips double-quoted strings (so ``${...}`` interpolations inside a string
    do not move the depth) and ``#`` / ``//`` comments.
    """
    depth = 0
    i = open_index
    n = len(text)
    while i < n:
        char = text[i]
        if char == '"':
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if char == "#" or (char == "/" and i + 1 < n and text[i + 1] == "/"):
            newline = text.find("\n", i)
            i = n if newline == -1 else newline + 1
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise AssertionError("unbalanced braces")


def _resource_blocks(text: str, resource_type: str) -> list[tuple[str, str]]:
    """Yield ``(name, block_text)`` for every top-level resource of a type."""
    blocks: list[tuple[str, str]] = []
    pattern = re.compile(
        r'resource\s+"' + re.escape(resource_type) + r'"\s+"([^"]+)"\s*\{'
    )
    for match in pattern.finditer(text):
        open_index = match.end() - 1
        close_index = _matching_brace(text, open_index)
        blocks.append((match.group(1), text[open_index : close_index + 1]))
    return blocks


def _nested_block(text: str, keyword: str) -> str | None:
    """Return the body of the first ``keyword { ... }`` block in ``text``."""
    match = re.search(r"\b" + re.escape(keyword) + r"\s*(?:=\s*)?\{", text)
    if match is None:
        return None
    open_index = match.end() - 1
    close_index = _matching_brace(text, open_index)
    return text[open_index : close_index + 1]


def _map_keys(map_body: str) -> set[str]:
    return set(
        re.findall(r'^\s*"?([A-Za-z0-9_]+)"?\s*=', map_body, flags=re.MULTILINE)
    )


def _label_descriptors(metric_descriptor_body: str) -> dict[str, str]:
    """Map each ``labels`` key to its declared ``value_type``."""
    descriptors: dict[str, str] = {}
    for match in re.finditer(r"\blabels\s*\{", metric_descriptor_body):
        open_index = match.end() - 1
        close_index = _matching_brace(metric_descriptor_body, open_index)
        body = metric_descriptor_body[open_index : close_index + 1]
        key_match = re.search(r'\bkey\s*=\s*"([^"]+)"', body)
        if key_match is None:
            continue
        type_match = re.search(r'\bvalue_type\s*=\s*"([^"]+)"', body)
        value_type = type_match.group(1) if type_match else "STRING"
        descriptors[key_match.group(1)] = value_type
    return descriptors


def _logging_metrics() -> list[tuple[Path, str, str]]:
    """Yield ``(path, name, block_text)`` for every logging metric in infra/."""
    metrics: list[tuple[Path, str, str]] = []
    for path in sorted(_INFRA_DIR.glob("*.tf")):
        text = path.read_text(encoding="utf-8")
        for name, block in _resource_blocks(text, "google_logging_metric"):
            metrics.append((path, name, block))
    return metrics


def test_at_least_one_logging_metric_is_discovered():
    # Guards against the parser silently matching nothing and every assertion
    # below passing vacuously.
    assert _logging_metrics(), "no google_logging_metric found in infra/*.tf"


def test_logging_metric_label_extractors_match_descriptor_labels():
    for path, name, block in _logging_metrics():
        extractors = _nested_block(block, "label_extractors")
        assert extractors is not None, f"{path}: {name} has no label_extractors"

        descriptor = _nested_block(block, "metric_descriptor")
        assert descriptor is not None, f"{path}: {name} has no metric_descriptor"

        extractor_keys = _map_keys(extractors)
        descriptor_labels = set(_label_descriptors(descriptor))

        assert extractor_keys == descriptor_labels, (
            f"{path}: {name}: label_extractors keys {sorted(extractor_keys)} do "
            f"not match metric_descriptor label keys {sorted(descriptor_labels)}; "
            "the Logging API requires one descriptor per extractor"
        )


def test_logging_metric_label_value_types_are_supported():
    for path, name, block in _logging_metrics():
        descriptor = _nested_block(block, "metric_descriptor")
        assert descriptor is not None
        for key, value_type in _label_descriptors(descriptor).items():
            assert value_type in _ALLOWED_LABEL_VALUE_TYPES, (
                f"{path}: {name}: label {key!r} has unsupported value_type "
                f"{value_type!r}; LabelDescriptor.ValueType is STRING, BOOL or INT64"
            )


def test_api_latency_labels_match_the_logged_json_types():
    metrics = {name: block for _, name, block in _logging_metrics()}
    descriptor = _nested_block(metrics["api_request_latency"], "metric_descriptor")
    assert descriptor is not None
    # _emit_request_log writes route: str, status: int, cold_start: bool.
    assert _label_descriptors(descriptor) == {
        "route": "STRING",
        "status": "INT64",
        "cold_start": "BOOL",
    }


def test_latency_dashboard_groups_only_by_declared_metric_labels():
    text = _INFRA_DIR.joinpath("main.tf").read_text(encoding="utf-8")
    dashboards = dict(_resource_blocks(text, "google_monitoring_dashboard"))
    dashboard = dashboards["api_latency"]

    metrics = {name: block for _, name, block in _logging_metrics()}
    descriptor = _nested_block(metrics["api_request_latency"], "metric_descriptor")
    assert descriptor is not None
    declared_labels = set(_label_descriptors(descriptor))

    referenced_labels: set[str] = set()
    for match in re.finditer(r"\btimeSeriesFilter\s*(?:=\s*)?\{", dashboard):
        open_index = match.end() - 1
        close_index = _matching_brace(dashboard, open_index)
        body = dashboard[open_index : close_index + 1]
        if "logging.googleapis.com/user/" not in body:
            continue
        referenced_labels |= set(
            re.findall(r"metric\.label\.([A-Za-z0-9_]+)", body)
        )

    undeclared = referenced_labels - declared_labels
    assert not undeclared, (
        f"dashboard groups by metric labels not declared by the metric: "
        f"{sorted(undeclared)}"
    )
    assert referenced_labels, "dashboard references no metric labels"
