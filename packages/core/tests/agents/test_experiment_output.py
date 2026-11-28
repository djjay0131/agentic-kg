"""The experiment output contract: tolerant reading, validating writing.

The 2026-11-28 staging run printed ``{"metrics": {"accuracy":
"inconclusive"}}`` and the run failed because ``MetricResult.value`` is a
float. These tests pin that *every* shape a generated script can print becomes
a reviewable result instead of an exception.
"""

from __future__ import annotations

import io
import math

import pytest
from agentic_kg.agents.experiment_io import coerce_metric_value, report
from agentic_kg.agents.experiment_output import parse_experiment_output


def test_the_exact_staging_payload_preserves_the_word_as_text():
    output = parse_experiment_output('{"metrics": {"accuracy": "inconclusive"}}')

    assert output.metrics == {}
    assert output.text_metrics == {"accuracy": "'inconclusive'"}
    assert any("not numeric" in note for note in output.parse_notes)


def test_numbers_numeric_strings_and_bools_become_numeric_metrics():
    output = parse_experiment_output(
        '{"metrics": {"a": 1, "b": "0.5", "c": true, "d": false}}'
    )

    assert output.metrics == {"a": 1.0, "b": 0.5, "c": 1.0, "d": 0.0}
    assert output.text_metrics == {}


def test_nan_and_infinity_are_routed_to_text_not_float_fields():
    output = parse_experiment_output(
        '{"metrics": {"nan": NaN, "pos": Infinity, "neg": -Infinity, "s": "nan"}}'
    )

    assert output.metrics == {}
    assert set(output.text_metrics) == {"nan", "pos", "neg", "s"}
    assert not any(math.isnan(value) for value in output.metrics.values())


def test_lists_dicts_and_null_are_preserved_as_text():
    output = parse_experiment_output(
        '{"metrics": {"a": [1, 2], "b": {"x": 1}, "c": null}}'
    )

    assert output.metrics == {}
    assert set(output.text_metrics) == {"a", "b", "c"}
    assert "a" in output.text_metrics


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "no json here\n",
        '{"metrics": {"accuracy": 0.9',
        "{{{ not json",
    ],
)
def test_malformed_or_absent_json_never_raises(stdout):
    output = parse_experiment_output(stdout)
    assert output.metrics == {}
    assert output.parse_notes


def test_extra_text_around_json_is_handled():
    output = parse_experiment_output(
        'result follows: {"metrics": {"accuracy": 0.9}} (done)'
    )
    assert output.metrics == {"accuracy": 0.9}


def test_multiple_json_lines_are_merged():
    output = parse_experiment_output(
        'log\n{"metrics": {"a": 1}}\n{"metrics": {"b": 2, "c": "word"}}\n'
    )
    assert output.metrics == {"a": 1.0, "b": 2.0}
    assert output.text_metrics == {"c": "'word'"}


def test_script_verdict_notes_and_artifacts_are_kept():
    output = parse_experiment_output(
        '{"metrics": {"a": 1}, "verdict": "Promising", '
        '"notes": ["toy run"], "artifacts": {"rows": 10}, "success": true}'
    )
    assert output.verdict == "promising"
    assert "toy run" in output.observations
    assert output.artifacts == {"rows": 10}


def test_an_unknown_verdict_is_noted_not_used():
    output = parse_experiment_output(
        '{"metrics": {"a": 1}, "verdict": "probably fine"}'
    )
    assert output.verdict is None
    assert any("unrecognised verdict" in note for note in output.parse_notes)


def test_non_utf8_bytes_are_decoded_with_replacement():
    output = parse_experiment_output(b'\xff\xfe{"metrics": {"a": 1}}')
    assert output.metrics == {"a": 1.0}


def test_two_megabytes_of_stdout_is_bounded_and_still_parsed():
    stdout = ("x" * 2_000_000) + '\n{"metrics": {"accuracy": 0.9}}'
    output = parse_experiment_output(stdout)
    assert output.metrics == {"accuracy": 0.9}


def test_bare_metrics_map_without_wrapper_is_accepted():
    output = parse_experiment_output('{"accuracy": 0.9, "f1": 0.8}')
    assert output.metrics == {"accuracy": 0.9, "f1": 0.8}


def test_report_coerces_non_numeric_metrics_into_notes():
    stream = io.StringIO()
    payload = report(
        metrics={"accuracy": 0.62, "verdict_metric": "inconclusive"},
        verdict="promising",
        notes=["simulated"],
        stream=stream,
    )
    assert payload["metrics"] == {"accuracy": 0.62}
    assert any("verdict_metric" in note for note in payload["notes"])
    assert '"verdict_metric": "inconclusive"' not in stream.getvalue()
    assert '"accuracy": 0.62' in stream.getvalue()


def test_report_output_is_valid_json_even_with_non_finite_values():
    stream = io.StringIO()
    report(metrics={"nan": float("nan"), "inf": float("inf")}, stream=stream)
    output = parse_experiment_output(stream.getvalue())
    assert output.metrics == {}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1, 1.0),
        (True, 1.0),
        (False, 0.0),
        ("0.25", 0.25),
        ("word", None),
        (None, None),
        ([1], None),
        (float("nan"), None),
    ],
)
def test_coerce_metric_value(value, expected):
    number, _note = coerce_metric_value(value)
    assert number == expected
