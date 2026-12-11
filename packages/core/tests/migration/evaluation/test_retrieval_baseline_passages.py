"""Passage construction and the committed retrieval-baseline report.

These need ``SectionChunker`` and the arm-B replay stack, so they live here with
the rest of the extra-installed evaluation suite.  The pure half -- BM25, the
metrics, honest nulls and fusion -- runs on a default install in
``tests/evaluation/test_retrieval_baseline.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytest.importorskip("kgis", reason="the opt-in 'migration' extra is not installed")

from agentic_kg.evaluation.retrieval_baseline import (  # noqa: E402
    build_passages,
    gold_spans,
    load_corpus_texts,
    load_questions,
    relevant_passages,
    render_markdown,
    run_baseline,
)
from agentic_kg.paths import load_layout  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[5]
CHAIN_ROOT = REPO_ROOT / "packages/core/tests/extraction/fixtures/ground_truth_chain"
FRAGMENT = re.compile(r"^sec:[a-z_]+#chars:\d+-\d+$")


def _corpus():
    return load_corpus_texts(CHAIN_ROOT)


def _questions(corpus):
    return load_questions(CHAIN_ROOT / "questions.v1.yml", corpus)


# --------------------------------------------------------------------------
# 3. Every gold quote maps to at least one passage
# --------------------------------------------------------------------------


def test_every_gold_quote_maps_to_at_least_one_passage() -> None:
    corpus = _corpus()
    question_set = _questions(corpus)
    passages = build_passages(corpus)
    spans = gold_spans(question_set, corpus)

    assert sum(len(spans[q.id]) for q in question_set.answerable) == sum(
        len(q.gold) for q in question_set.answerable
    )
    for question in question_set.answerable:
        mapped = relevant_passages(spans[question.id], passages)
        assert mapped, f"{question.id}: chunking lost all of its gold quotes"
        for fragment in mapped:
            assert FRAGMENT.match(fragment), fragment


# --------------------------------------------------------------------------
# The committed derived view is what the runner renders
# --------------------------------------------------------------------------


def _artifacts_evaluation():
    return load_layout(start=Path(__file__)).artifacts / "evaluation"


def _importer_output():
    return load_layout(start=Path(__file__)).artifacts / "ground-truth" / "importer-output"


def _committed_report_path(question_set) -> Path:
    return _artifacts_evaluation() / f"retrieval-baseline-{question_set.sha256[:8]}.md"


def test_the_committed_report_is_what_the_runner_renders() -> None:
    corpus = _corpus()
    question_set = _questions(corpus)
    committed_path = _committed_report_path(question_set)
    assert committed_path.is_file(), (
        f"committed report missing at {committed_path.name}; regenerate it with the module"
    )
    committed = committed_path.read_text(encoding="utf-8")

    match = re.search(r"^- Commit: `([^`]+)`$", committed, re.MULTILINE)
    assert match is not None, "the committed report does not stamp a commit"
    report = run_baseline(
        question_set,
        corpus,
        build_passages(corpus),
        commit=match.group(1),
        importer_output=_importer_output(),
    )
    assert render_markdown(report) == committed, (
        "the committed report is stale; regenerate it with "
        "python -m agentic_kg.evaluation.retrieval_baseline"
    )
