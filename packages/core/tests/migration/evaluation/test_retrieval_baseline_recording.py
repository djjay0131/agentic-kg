"""Retrieval baseline arm B over a small fake live-extraction capture.

The committed ``tiny_capture.json`` is not a model recording: it is a tiny
synthetic prompt→response fixture that pins the ``replay_client_from_file``
wiring, the recording coverage marker and the hard ``ReplayMiss`` on a prompt
the capture does not hold.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from agentic_kg.evaluation.retrieval_baseline import (
    GoldQuote,
    Question,
    QuestionSet,
    build_graph_arm,
    build_passages,
    render_markdown,
    run_baseline,
)
from agentic_kg.migration.ingestion._contracts import ReplayMiss

REPO_ROOT = Path(__file__).resolve().parents[5]
TINY_CAPTURE = (
    REPO_ROOT / "packages/core/tests/evaluation/fixtures/tiny_capture.json"
)
TINY_TEXT = (
    "A Tiny Graph Paper For Retrieval Tests\n\n"
    "Abstract\n"
    "We study retrieval over knowledge graphs in a controlled setting. "
    "A tiny graph improves passage ranking in our study. "
    "The graph stores concepts and relations extracted from the text. "
    "Retrieval over the graph finds relevant passages for a research question.\n"
)


def _question_set() -> QuestionSet:
    return QuestionSet(
        version=1,
        status="draft",
        sha256="0" * 64,
        questions=(
            Question(
                id="q1",
                kind="single_fact",
                question="retrieval knowledge graph",
                papers=("cskg",),
                gold=(
                    GoldQuote(
                        "cskg",
                        "We study retrieval over knowledge graphs in a controlled setting.",
                    ),
                ),
                reference_answer="retrieval over knowledge graphs",
            ),
        ),
    )


def test_the_fake_capture_fixture_exists() -> None:
    assert TINY_CAPTURE.is_file()


def test_graph_arm_replays_the_recording_fixture_and_marks_coverage() -> None:
    corpus = {"cskg": TINY_TEXT}
    passages = build_passages(corpus)
    arm = build_graph_arm(
        _question_set(),
        corpus,
        passages,
        importer_output=None,
        graph_recording=TINY_CAPTURE,
    )

    assert arm.available
    assert arm.coverage is not None
    assert arm.coverage["client"] == "recording"
    assert arm.coverage["recording"] == TINY_CAPTURE.name
    assert arm.coverage["papers_with_candidates"] == ["cskg"]
    assert arm.scores is not None
    scores = arm.scores["q1"]
    assert any(score > 0.0 for score in scores.values())


def test_run_baseline_uses_the_recording_and_renders_the_marker() -> None:
    corpus = {"cskg": TINY_TEXT}
    report = run_baseline(
        _question_set(),
        corpus,
        build_passages(corpus),
        commit="deadbeef",
        graph_recording=TINY_CAPTURE,
    )
    assert report["arms"]["B"]["available"] is True
    assert report["arms"]["B"]["coverage"]["client"] == "recording"
    rendered = render_markdown(report)
    assert "live extraction recording" in rendered
    assert TINY_CAPTURE.name in rendered


def test_replay_miss_is_a_hard_error_for_an_unrecorded_prompt() -> None:
    other_text = (
        "A Different Paper\n\n"
        "Abstract\n"
        "This text is different enough that the prompt hash does not match the tiny "
        "capture at all. Completely other words appear here for the test.\n"
    )
    corpus = {"cskg": other_text}
    with pytest.raises(ReplayMiss):
        build_graph_arm(
            _question_set(),
            corpus,
            build_passages(corpus),
            importer_output=None,
            graph_recording=TINY_CAPTURE,
        )


def test_a_missing_recording_path_is_an_error(tmp_path: Path) -> None:
    corpus = {"cskg": TINY_TEXT}
    with pytest.raises(FileNotFoundError):
        build_graph_arm(
            _question_set(),
            corpus,
            build_passages(corpus),
            importer_output=None,
            graph_recording=tmp_path / "missing-capture.json",
        )
