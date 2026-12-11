"""Retrieval baseline: model-free, network-free, clock-free.

The heavy half of this suite -- passage construction over the real corpus and the
committed report -- lives beside the migration-evaluation tests because arm B and
``SectionChunker`` need the opt-in ``migration`` extra.  Everything here runs on
a default install against toy text, so the BM25 formula, the metrics, honest
nulls and fusion are exercised where they are cheapest to keep honest.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from agentic_kg.evaluation.retrieval_baseline import (
    ArmResult,
    BM25Index,
    GoldQuote,
    GraphArmData,
    Passage,
    Question,
    QuestionSet,
    build_report,
    question_metrics,
    reciprocal_rank_fusion,
    score_graph_arm,
)

FIXTURE_TEXT = "alpha beta gamma delta. epsilon zeta eta theta. iota kappa lambda mu."
FIRST = FIXTURE_TEXT.index(". ") + 2
SECOND = FIXTURE_TEXT.index(". ", FIRST) + 2


def _passage(slug: str, section: str, start: int, end: int) -> Passage:
    fragment = f"sec:{section}#chars:{start}-{end}"
    return Passage("p", section, start, end, FIXTURE_TEXT[start:end], fragment)


def _passages() -> dict[str, list[Passage]]:
    return {
        "p": [
            _passage("p", "introduction", 0, FIRST),
            _passage("p", "methods", FIRST, SECOND),
            _passage("p", "results", SECOND, len(FIXTURE_TEXT)),
        ]
    }


def _question_set() -> QuestionSet:
    return QuestionSet(
        version=1,
        status="draft",
        sha256="0123456789abcdef",
        questions=(
            Question(
                id="q1",
                kind="single_fact",
                question="alpha beta",
                papers=("p",),
                gold=(GoldQuote("p", "alpha beta gamma"),),
                reference_answer="alpha",
            ),
            Question(
                id="q2",
                kind="single_fact",
                question="iota kappa",
                papers=("p",),
                gold=(GoldQuote("p", "iota kappa"),),
                reference_answer="iota",
            ),
            Question(
                id="q3",
                kind="unanswerable",
                question="nothing here",
                papers=(),
                gold=(),
                reference_answer="cannot answer",
            ),
        ),
    )


def _arm(name: str, rankings: dict[str, list[str]]) -> ArmResult:
    scores: dict[str, dict[str, float]] = {}
    for question_id, ranking in rankings.items():
        scores[question_id] = {
            fragment: float(len(ranking) - position)
            for position, fragment in enumerate(ranking)
        }
    return ArmResult(name=name, definition=f"toy {name}", scores=scores)


# --------------------------------------------------------------------------
# 1. Two runs produce byte-identical JSON
# --------------------------------------------------------------------------


def test_two_runs_produce_byte_identical_json() -> None:
    passages = _passages()
    corpus = {"p": FIXTURE_TEXT}
    fragments = [passage.fragment for passage in passages["p"]]
    arms = (
        _arm("A", {"q1": [fragments[0]], "q2": [fragments[2]]}),
        _arm("B", {"q1": [fragments[0]], "q2": [fragments[1]]}),
        _arm("C", {"q1": [fragments[0]], "q2": [fragments[1]]}),
    )
    first = build_report(
        _question_set(), corpus, passages, arms, commit="deadbeef", seed=0, resamples=50
    )
    second = build_report(
        _question_set(), corpus, passages, arms, commit="deadbeef", seed=0, resamples=50
    )
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


# --------------------------------------------------------------------------
# 2. Hand-computed BM25 and metrics
# --------------------------------------------------------------------------


def test_bm25_matches_the_hand_computed_toy_scores() -> None:
    index = BM25Index(["alpha beta beta", "beta gamma", "delta"])
    scores = index.scores("beta")
    # N=3, df(beta)=2, avgdl=2.0, idf=ln(1+1.5/2.5)=0.47000362924573563.
    assert scores[0] == pytest.approx(0.5784660052255207)
    assert scores[1] == pytest.approx(0.4700036292457356)
    assert scores[2] == pytest.approx(0.0)
    assert scores[0] > scores[1] > scores[2]


def test_metrics_match_hand_computed_values() -> None:
    ranking = ["p2", "p1", "p4", "p3"]
    relevant = {"p1", "p3"}
    values = question_metrics(ranking, relevant, cutoffs=(1, 2, 5), ndcg_cutoff=4)
    assert values["recall@1"] == pytest.approx(0.0)
    assert values["recall@2"] == pytest.approx(0.5)
    assert values["recall@5"] == pytest.approx(1.0)
    assert values["mrr"] == pytest.approx(0.5)
    expected_ndcg = (1 / math.log2(3) + 1 / math.log2(5)) / (
        1 / math.log2(2) + 1 / math.log2(3)
    )
    assert values["ndcg@4"] == pytest.approx(expected_ndcg)


# --------------------------------------------------------------------------
# 4. MRR 1.0 and 0 are counted, not dropped
# --------------------------------------------------------------------------


def test_mrr_one_and_zero_are_both_counted() -> None:
    passages = _passages()
    fragments = [p.fragment for p in passages["p"]]
    arm = _arm(
        "A",
        {
            # q1's gold passage is ranked first -> MRR 1.0.
            "q1": [fragments[0], fragments[1], fragments[2]],
            # q2's gold passage is not retrieved at all -> MRR 0.0, and must stay
            # in the denominator rather than being silently skipped.
            "q2": [fragments[0], fragments[1]],
        },
    )
    report = build_report(
        _question_set(),
        {"p": FIXTURE_TEXT},
        passages,
        (arm,),
        commit="deadbeef",
        seed=0,
        resamples=50,
    )
    mrr = report["metrics"]["passage"]["A"]["mrr"]
    assert mrr["value"] == pytest.approx(0.5)
    assert mrr["n"] == 2


# --------------------------------------------------------------------------
# 5. An empty arm B is an honest null, not zeros
# --------------------------------------------------------------------------


def test_empty_graph_arm_is_an_honest_null() -> None:
    arm = score_graph_arm(
        _question_set(),
        _passages(),
        GraphArmData(candidate_texts={}, candidate_passages={}, relations=()),
    )
    assert not arm.available
    assert arm.scores is None
    assert arm.note and "no candidates" in arm.note


# --------------------------------------------------------------------------
# 6. Fusion is order-independent
# --------------------------------------------------------------------------


def test_fusion_is_order_independent() -> None:
    ranking_a = ["a", "b", "c"]
    ranking_b = ["c", "a", "d"]
    assert reciprocal_rank_fusion(ranking_a, ranking_b) == reciprocal_rank_fusion(
        ranking_b, ranking_a
    )


# --------------------------------------------------------------------------
# The fixture set and its reference checker agree with this module's loader
# --------------------------------------------------------------------------

CHAIN_ROOT = (
    Path(__file__).resolve().parents[1]
    / "extraction"
    / "fixtures"
    / "ground_truth_chain"
)


def test_fixture_question_set_validates_and_is_stamped() -> None:
    from agentic_kg.evaluation.retrieval_baseline import load_corpus_texts, load_questions

    corpus = load_corpus_texts(CHAIN_ROOT)
    question_set = load_questions(CHAIN_ROOT / "questions.v1.yml", corpus)
    assert question_set.status == "draft"
    assert question_set.provisional
    assert question_set.sha256 == (
        "56629cf3f5037daffb01ed2e6e0ba96bb9f370460b8f64c630838c1f08b20afc"
    )
    assert len(question_set.questions) == 30
    assert len(question_set.answerable) == 27
    assert len(question_set.unanswerable) == 3


def test_the_reference_checker_accepts_the_same_fixture() -> None:
    import importlib.util

    from agentic_kg.evaluation.retrieval_baseline import load_corpus_texts, load_questions

    spec = importlib.util.spec_from_file_location(
        "ground_truth_chain_check_questions", CHAIN_ROOT / "check_questions.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.main([str(CHAIN_ROOT / "questions.v1.yml")]) == 0
    # The module's own loader accepts the same file, so the two checks cannot
    # silently disagree about what a valid question set is.
    assert load_questions(
        CHAIN_ROOT / "questions.v1.yml", load_corpus_texts(CHAIN_ROOT)
    ).status == "draft"
