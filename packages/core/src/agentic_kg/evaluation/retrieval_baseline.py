"""Model-free retrieval baseline over the ground-truth-chain question set.

This is item 8 of the research-workflow patterns note (§5.1) and closes part of
backlog D-3 / V-2.  It answers one question: for a research question, does
retrieval that uses the graph return answering passages more often than plain
full-text search over the same papers?

Three arms are compared over the same eight committed paper texts, with no model
call, no network and no clock:

``A`` full text
    BM25 Okapi (``k1=1.5``, ``b=0.75``) over passage text, with a fixed
    tokenizer (NFKC, casefold, split on non-alphanumerics).

``B`` graph
    The deterministic ``new`` ledger arm of the migration evaluation.  Replayed
    completions are run through the shadow pipeline, exported as arm records and
    passed to :func:`agentic_kg.migration.evaluation.arms.build_new_arm`, which
    yields candidates and evidence.  A passage is scored by BM25 of the question
    against the texts of the candidates evidenced in it, plus one relation hop at
    a fixed discount of ``0.5``.  **Graded on ledger-level candidates, not the
    canonical graph** (D-8.5): almost nothing auto-applies, so a canonical-only
    arm would measure the admission policy rather than retrieval.

``C`` fused
    Reciprocal rank fusion of ``A`` and ``B`` (``k=60``).

There is deliberately no dense arm (D-8.4) and no pass threshold (D-8.6).  The
three unanswerable questions are excluded from ranking metrics and reported
separately as the top score per arm (D-8.3).  A metric with no denominator is an
honest null, following :mod:`agentic_kg.evaluation.metrics`.

The question file is stamped with its SHA-256 and ``status``; while the status is
``draft`` every number is labelled provisional.  No argument has a literal
default path: the CLI takes ``--questions``, ``--corpus``, ``--out-json`` and
``--out-md``, and arm B takes its replay fixtures from ``--importer-output``.

Entry point: ``python -m agentic_kg.evaluation.retrieval_baseline``.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import random
import re
import subprocess
import sys
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from agentic_kg.evaluation.metrics import MIN_CI_RESAMPLES

#: The design note this report projects.  Named by title, never by path.
DESIGN_NOTE = (
    "agentic-kg — Patterns from an external research-desk workflow: "
    "decisions and plan (2026-12-07)"
)
#: The feature spec this report projects.  Named by title, never by path.
FEATURE_SPEC = "Retrieval baseline (retrieval-baseline)"

DEFAULT_K = 10
DEFAULT_SEED = 0
DEFAULT_RESAMPLES = 1000

BM25_K1 = 1.5
BM25_B = 0.75
RRF_K = 60
HOP_DISCOUNT = 0.5

#: The cutoffs the spec fixes, independent of ``--k``.
RECALL_CUTOFFS: tuple[int, ...] = (5, 10)
NDCG_CUTOFF = 10

ANSWERABLE_KINDS: tuple[str, ...] = (
    "single_fact",
    "multi_fact",
    "cross_paper",
    "comparison",
)
UNANSWERABLE_KIND = "unanswerable"
VALID_KINDS: frozenset[str] = frozenset((*ANSWERABLE_KINDS, UNANSWERABLE_KIND))

TOTAL_QUESTIONS = 30
EXACT_KIND_COUNTS = {UNANSWERABLE_KIND: 3}
APPROX_KIND_COUNTS = {
    "single_fact": 12,
    "multi_fact": 6,
    "cross_paper": 6,
    "comparison": 3,
}
APPROX_TOLERANCE = 2
MIN_QUOTE_WORDS = 8
MAX_QUOTE_WORDS = 40
MIN_TOUCHES_PER_PAPER = 2

_WHITESPACE = re.compile(r"\s+")
_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_PAPER_FILE = re.compile(r"^paper_(?P<slug>.+)\.txt$")


# --------------------------------------------------------------------------
# Text normalization
# --------------------------------------------------------------------------


def normalize_whitespace(text: str) -> str:
    """Collapse internal whitespace to single spaces and strip the ends."""
    return _WHITESPACE.sub(" ", text).strip()


def normalize_with_offsets(text: str) -> tuple[str, list[int]]:
    """Return ``(normalized, offsets)`` mapping each normalized char to raw.

    The gold quotes are stored with internal whitespace normalized
    (``check_questions.py``'s convention), while passage spans are raw character
    offsets in the paper text.  Comparing the two requires a map back from the
    normalized string to the raw one, or every quote that crosses a newline would
    be scored against the wrong span.
    """
    out: list[str] = []
    offsets: list[int] = []
    previous_space = False
    for index, char in enumerate(text):
        if char.isspace():
            if out and not previous_space:
                out.append(" ")
                offsets.append(index)
                previous_space = True
            continue
        out.append(char)
        offsets.append(index)
        previous_space = False
    while out and out[-1] == " ":
        out.pop()
        offsets.pop()
    return "".join(out), offsets


def tokenize(text: str) -> list[str]:
    """NFKC, casefold, then split on non-alphanumerics."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    return _TOKEN.findall(folded)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 16), b""):
            digest.update(block)
    return digest.hexdigest()


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GoldQuote:
    paper: str
    quote: str


@dataclass(frozen=True)
class Question:
    id: str
    kind: str
    question: str
    papers: tuple[str, ...]
    gold: tuple[GoldQuote, ...]
    reference_answer: str

    @property
    def answerable(self) -> bool:
        return self.kind != UNANSWERABLE_KIND


@dataclass(frozen=True)
class QuestionSet:
    version: Any
    status: str
    sha256: str
    questions: tuple[Question, ...]

    @property
    def answerable(self) -> tuple[Question, ...]:
        return tuple(q for q in self.questions if q.answerable)

    @property
    def unanswerable(self) -> tuple[Question, ...]:
        return tuple(q for q in self.questions if not q.answerable)

    @property
    def provisional(self) -> bool:
        return self.status.strip().casefold() != "approved"


def load_corpus_texts(corpus_dir: Path | str) -> dict[str, str]:
    """Load ``paper_<slug>.txt`` files from ``corpus_dir``, sorted by slug."""
    root = Path(corpus_dir)
    if not root.is_dir():
        raise ValueError(f"corpus directory not found: {root}")
    texts: dict[str, str] = {}
    for path in sorted(root.iterdir()):
        match = _PAPER_FILE.match(path.name)
        if match is None or not path.is_file():
            continue
        texts[match.group("slug")] = path.read_text(encoding="utf-8")
    if not texts:
        raise ValueError(f"no paper_<slug>.txt files in {root}")
    return texts


def _validate_questions(
    payload: Mapping[str, Any], texts: Mapping[str, str]
) -> tuple[Question, ...]:
    """Validate the question set with the rules ``check_questions.py`` enforces."""
    errors: list[str] = []
    raw_questions = payload.get("questions") or []
    if not isinstance(raw_questions, list):
        raise ValueError("questions: 'questions' must be a list")
    if len(raw_questions) != TOTAL_QUESTIONS:
        errors.append(f"expected {TOTAL_QUESTIONS} questions, found {len(raw_questions)}")

    ids = [entry.get("id") for entry in raw_questions if isinstance(entry, dict)]
    for question_id, count in Counter(ids).items():
        if count > 1:
            errors.append(f"duplicate id {question_id!r} ({count}x)")

    kind_counts: Counter[str] = Counter()
    touches: Counter[str] = Counter()
    questions: list[Question] = []
    for entry in raw_questions:
        if not isinstance(entry, dict):
            errors.append("a question entry is not a mapping")
            continue
        question_id = entry.get("id")
        kind = entry.get("kind")
        if kind not in VALID_KINDS:
            errors.append(f"{question_id}: invalid kind {kind!r}")
        kind_counts[str(kind)] += 1
        for field_name in ("question", "reference_answer"):
            if not str(entry.get(field_name) or "").strip():
                errors.append(f"{question_id}: missing {field_name}")

        raw_gold = entry.get("gold")
        if raw_gold is None:
            errors.append(f"{question_id}: gold key missing")
            raw_gold = []
        if not isinstance(raw_gold, list):
            errors.append(f"{question_id}: gold must be a list")
            raw_gold = []

        listed_papers = tuple(entry.get("papers") or ())
        for paper in listed_papers:
            if paper not in texts:
                errors.append(f"{question_id}: unknown paper {paper!r} in papers")

        gold: list[GoldQuote] = []
        gold_papers: set[str] = set()
        for position, item in enumerate(raw_gold):
            if not isinstance(item, dict):
                errors.append(f"{question_id}.gold[{position}]: not a mapping")
                continue
            paper = item.get("paper")
            quote = item.get("quote") or ""
            tag = f"{question_id}.gold[{position}]"
            if paper not in texts:
                errors.append(f"{tag}: unknown paper {paper!r}")
                continue
            gold_papers.add(str(paper))
            normalised = normalize_whitespace(str(quote))
            words = len(normalised.split(" ")) if normalised else 0
            if not MIN_QUOTE_WORDS <= words <= MAX_QUOTE_WORDS:
                errors.append(
                    f"{tag}: quote has {words} words "
                    f"(want {MIN_QUOTE_WORDS}-{MAX_QUOTE_WORDS})"
                )
            if normalised not in normalize_whitespace(texts[str(paper)]):
                errors.append(f"{tag}: quote not found in paper_{paper}.txt")
            gold.append(GoldQuote(paper=str(paper), quote=str(quote)))

        if kind == UNANSWERABLE_KIND:
            if gold:
                errors.append(f"{question_id}: unanswerable question must have empty gold")
        elif not gold:
            errors.append(f"{question_id}: answerable question has empty gold")

        if set(listed_papers) != gold_papers and kind != UNANSWERABLE_KIND:
            errors.append(
                f"{question_id}: papers {sorted(listed_papers)} "
                f"!= gold papers {sorted(gold_papers)}"
            )
        if kind == "cross_paper" and len(gold_papers) < 2:
            errors.append(
                f"{question_id}: cross_paper needs >=2 distinct papers, "
                f"has {sorted(gold_papers)}"
            )
        if kind in ("single_fact", "multi_fact") and len(gold_papers) != 1:
            errors.append(
                f"{question_id}: {kind} should cite exactly one paper, "
                f"has {sorted(gold_papers)}"
            )
        if kind == "single_fact" and len(gold) != 1:
            errors.append(f"{question_id}: single_fact should have 1 quote, has {len(gold)}")
        if kind == "multi_fact" and not 2 <= len(gold) <= 3:
            errors.append(f"{question_id}: multi_fact should have 2-3 quotes, has {len(gold)}")
        for paper in gold_papers:
            touches[paper] += 1

        questions.append(
            Question(
                id=str(question_id),
                kind=str(kind),
                question=str(entry.get("question") or ""),
                papers=listed_papers,
                gold=tuple(gold),
                reference_answer=str(entry.get("reference_answer") or ""),
            )
        )

    for kind, wanted in EXACT_KIND_COUNTS.items():
        if kind_counts[kind] != wanted:
            errors.append(f"kind {kind}: expected exactly {wanted}, found {kind_counts[kind]}")
    for kind, wanted in APPROX_KIND_COUNTS.items():
        if abs(kind_counts[kind] - wanted) > APPROX_TOLERANCE:
            errors.append(
                f"kind {kind}: expected ~{wanted} (+/-{APPROX_TOLERANCE}), "
                f"found {kind_counts[kind]}"
            )
    for slug in texts:
        if touches[slug] < MIN_TOUCHES_PER_PAPER and any(
            slug in q.papers for q in questions
        ):
            errors.append(
                f"paper {slug}: touched by {touches[slug]} questions "
                f"(want >= {MIN_TOUCHES_PER_PAPER})"
            )

    if errors:
        raise ValueError("; ".join(errors))
    return tuple(questions)


def load_questions(path: Path | str, corpus: Mapping[str, str]) -> QuestionSet:
    """Load and validate ``questions.v1.yml`` against the corpus texts."""
    question_path = Path(path)
    if not question_path.is_file():
        raise ValueError(f"question set not found: {question_path}")
    payload = yaml.safe_load(question_path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"{question_path} is not a YAML mapping")
    status = str(payload.get("status") or "").strip()
    if not status:
        raise ValueError(f"{question_path} declares no status")
    questions = _validate_questions(payload, corpus)
    return QuestionSet(
        version=payload.get("version"),
        status=status,
        sha256=file_sha256(question_path),
        questions=questions,
    )


# --------------------------------------------------------------------------
# Passages
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Passage:
    """One section region, addressed by the spec's fragment grammar."""

    doc_slug: str
    section_slug: str
    start: int
    end: int
    text: str
    fragment: str


def build_passages(corpus: Mapping[str, str]) -> dict[str, list[Passage]]:
    """Segment every paper into section regions.

    A region is a :class:`~agentic_kg.migration.ingestion.documents.SectionChunker`
    content span *extended to the next chunk's start*.  The extension matters:
    the segmenter does not claim every character (running headers, an index-terms
    line, the tail of an abstract it truncated), and a passage that stopped at the
    chunk's own end would silently orphan a gold quote sitting in that gap.  The
    spec's test 3 fails loudly if a quote still has no region; on the committed
    corpus the extension is what makes it pass.
    """
    from agentic_kg.migration.ingestion._contracts import Document
    from agentic_kg.migration.ingestion.documents import SectionChunker

    chunker = SectionChunker(keep=None)
    passages: dict[str, list[Passage]] = {}
    for slug in sorted(corpus):
        text = corpus[slug]
        document = Document(
            doc_id=slug,
            text=text,
            source_type="pdf",
            locator=f"paper://corpus/{slug}",
            metadata={"slug": slug},
        )
        chunks = chunker.chunk(document)
        regions: list[Passage] = []
        for position, chunk in enumerate(chunks):
            start = chunk.start
            end = chunks[position + 1].start if position + 1 < len(chunks) else len(text)
            if end <= start:
                continue
            regions.append(
                Passage(
                    doc_slug=slug,
                    section_slug=chunk.section_slug,
                    start=start,
                    end=end,
                    text=text[start:end],
                    fragment=f"sec:{chunk.section_slug}#chars:{start}-{end}",
                )
            )
        passages[slug] = regions
    return passages


def gold_spans(
    question_set: QuestionSet, corpus: Mapping[str, str]
) -> dict[str, list[tuple[str, int, int]]]:
    """``question id -> [(paper, raw start, raw end)]`` for every gold quote."""
    normalized: dict[str, tuple[str, list[int]]] = {
        slug: normalize_with_offsets(text) for slug, text in corpus.items()
    }
    spans: dict[str, list[tuple[str, int, int]]] = {}
    for question in question_set.questions:
        found: list[tuple[str, int, int]] = []
        for gold in question.gold:
            text, offsets = normalized[gold.paper]
            quote = normalize_whitespace(gold.quote)
            position = text.find(quote)
            if position < 0:
                raise ValueError(
                    f"{question.id}: gold quote not found in {gold.paper} after normalization"
                )
            start = offsets[position]
            end = offsets[position + len(quote) - 1] + 1
            found.append((gold.paper, start, end))
        spans[question.id] = found
    return spans


def relevant_passages(
    spans: Sequence[tuple[str, int, int]], passages_by_slug: Mapping[str, Sequence[Passage]]
) -> set[str]:
    """Passages overlapping a gold quote span by at least half the quote's length."""
    relevant: set[str] = set()
    for paper, quote_start, quote_end in spans:
        quote_length = quote_end - quote_start
        if quote_length <= 0:
            continue
        for passage in passages_by_slug.get(paper, ()):
            overlap = min(passage.end, quote_end) - max(passage.start, quote_start)
            if overlap >= quote_length / 2:
                relevant.add(passage.fragment)
    return relevant


# --------------------------------------------------------------------------
# BM25
# --------------------------------------------------------------------------


class BM25Index:
    """Okapi BM25 over a fixed document set, deterministic and dependency-free."""

    def __init__(self, documents: Sequence[str], *, k1: float = BM25_K1, b: float = BM25_B):
        self.k1 = k1
        self.b = b
        self._documents = [tokenize(document) for document in documents]
        self._lengths = [len(tokens) for tokens in self._documents]
        self._average_length = (
            sum(self._lengths) / len(self._lengths) if self._lengths else 0.0
        )
        document_frequency: Counter[str] = Counter()
        for tokens in self._documents:
            document_frequency.update(set(tokens))
        total = len(self._documents)
        self._idf = {
            term: math.log(1.0 + (total - frequency + 0.5) / (frequency + 0.5))
            for term, frequency in document_frequency.items()
        }

    def scores(self, query: str) -> list[float]:
        terms = tokenize(query)
        results: list[float] = []
        for tokens, length in zip(self._documents, self._lengths, strict=True):
            frequencies = Counter(tokens)
            score = 0.0
            for term in terms:
                frequency = frequencies.get(term, 0)
                if frequency == 0:
                    continue
                idf = self._idf.get(term, 0.0)
                if self._average_length > 0.0:
                    denominator = frequency + self.k1 * (
                        1.0 - self.b + self.b * length / self._average_length
                    )
                else:
                    denominator = float(frequency)
                score += idf * frequency * (self.k1 + 1.0) / denominator
            results.append(score)
        return results


# --------------------------------------------------------------------------
# Arms
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ArmResult:
    """One arm's per-question passage scores, or the reason it has none.

    ``scores is None`` is the honest null: the arm could not be measured, which
    is not the same fact as a measured zero.
    """

    name: str
    definition: str
    scores: dict[str, dict[str, float]] | None = None
    note: str | None = None
    coverage: dict[str, Any] | None = None

    @property
    def available(self) -> bool:
        return self.scores is not None


def all_passages(passages_by_slug: Mapping[str, Sequence[Passage]]) -> list[Passage]:
    return [passage for slug in sorted(passages_by_slug) for passage in passages_by_slug[slug]]


def rank_from_scores(scores: Mapping[str, float], k: int) -> list[str]:
    """Rank positively-scored passages, ties broken by fragment for determinism."""
    ranked = [fragment for fragment, score in scores.items() if score > 0.0]
    ranked.sort(key=lambda fragment: (-scores[fragment], fragment))
    return ranked[:k]


def arm_full_text(
    question_set: QuestionSet,
    passages_by_slug: Mapping[str, Sequence[Passage]],
    *,
    k: int = DEFAULT_K,
) -> ArmResult:
    """Arm A: BM25 over passage text."""
    passages = all_passages(passages_by_slug)
    index = BM25Index([passage.text for passage in passages])
    scores: dict[str, dict[str, float]] = {}
    for question in question_set.questions:
        raw = index.scores(question.question)
        scores[question.id] = {
            passage.fragment: raw[position] for position, passage in enumerate(passages)
        }
    return ArmResult(
        name="A",
        definition="BM25 Okapi (k1=1.5, b=0.75) over passage text",
        scores=scores,
    )


def _locate_passage(
    passages: Sequence[Passage], content: str | None
) -> Passage | None:
    """The passage whose text begins with an evidence quote's content.

    The ledger arm's evidence content is the ``SectionChunker`` chunk text, which
    is a prefix of the extended region that contains it.
    """
    if not content:
        return None
    for passage in sorted(passages, key=lambda item: item.start):
        if passage.text.startswith(content):
            return passage
    for passage in sorted(passages, key=lambda item: item.start):
        if content.startswith(passage.text):
            return passage
    return None


@dataclass(frozen=True)
class GraphArmData:
    """The ledger arm's candidate texts, passage grounding and relation edges."""

    candidate_texts: dict[str, str]
    candidate_passages: dict[str, tuple[str, ...]]
    relations: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    candidate_papers: frozenset[str] = frozenset()


def score_graph_arm(
    question_set: QuestionSet,
    passages_by_slug: Mapping[str, Sequence[Passage]],
    data: GraphArmData,
    *,
    k: int = DEFAULT_K,
    coverage: dict[str, Any] | None = None,
) -> ArmResult:
    """Arm B: BM25 of the question against the candidates evidenced in a passage."""
    definition = (
        "BM25 of the question against the texts of ledger candidates evidenced in "
        f"the passage, plus one relation hop at discount {HOP_DISCOUNT}"
    )
    if not data.candidate_texts:
        return ArmResult(
            name="B",
            definition=definition,
            scores=None,
            note=(
                "the deterministic ledger arm produced no candidates, so there is "
                "no graph evidence to rank; reported as unavailable, not as zeros"
            ),
            coverage=coverage,
        )

    candidate_ids = sorted(data.candidate_texts)
    index = BM25Index([data.candidate_texts[candidate_id] for candidate_id in candidate_ids])
    scores: dict[str, dict[str, float]] = {}
    for question in question_set.questions:
        raw = index.scores(question.question)
        candidate_scores = {
            candidate_id: raw[position]
            for position, candidate_id in enumerate(candidate_ids)
        }

        passage_scores: dict[str, float] = {}
        for candidate_id, fragments in data.candidate_passages.items():
            value = candidate_scores.get(candidate_id, 0.0)
            if value <= 0.0:
                continue
            for fragment in fragments:
                passage_scores[fragment] = max(passage_scores.get(fragment, 0.0), value)

        for source, target in data.relations:
            value = candidate_scores.get(source, 0.0)
            if value <= 0.0:
                continue
            contribution = value * HOP_DISCOUNT
            for fragment in data.candidate_passages.get(target, ()):
                passage_scores[fragment] = max(
                    passage_scores.get(fragment, 0.0), contribution
                )

        for passage in all_passages(passages_by_slug):
            passage_scores.setdefault(passage.fragment, 0.0)
        scores[question.id] = passage_scores
    return ArmResult(name="B", definition=definition, scores=scores, coverage=coverage)


_RECORDING_SUMMARY_KEYS = (
    "mode",
    "model",
    "reasoning_effort",
    "actual_cost_usd",
    "utc_time",
    "calls",
    "responses",
    "requested_calls",
    "papers",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "max_usd",
    "status",
    "git_sha",
)


def _load_recording_summary(recording_path: Path) -> dict[str, Any] | None:
    """The ``<stem>.summary.json`` written beside a recording, if present."""
    summary_path = recording_path.with_name(recording_path.stem + ".summary.json")
    if not summary_path.is_file():
        return None
    try:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return {key: payload[key] for key in _RECORDING_SUMMARY_KEYS if key in payload}


def build_graph_arm(
    question_set: QuestionSet,
    corpus: Mapping[str, str],
    passages_by_slug: Mapping[str, Sequence[Passage]],
    *,
    importer_output: Path | str | None,
    graph_recording: Path | str | None = None,
    recording_run_id: str | None = None,
    k: int = DEFAULT_K,
) -> ArmResult:
    """Build arm B from the deterministic migration-evaluation ledger arm.

    When ``graph_recording`` names a committed live-model recording, the arm
    replays it with :func:`replay_client_from_file`; otherwise it falls back to
    :func:`importer_replay_client` (the legacy-importer-derived fixture).  A
    prompt the recording does not hold raises ``ReplayMiss`` rather than
    silently shrinking the arm.
    """
    recording_path = Path(graph_recording) if graph_recording is not None else None
    if recording_path is not None and not recording_path.is_file():
        raise FileNotFoundError(
            f"extraction recording not found: {recording_path}"
        )
    using_recording = recording_path is not None
    if using_recording:
        definition = (
            "the deterministic `new` ledger arm (`build_new_arm` over a recorded "
            "model completion replay), plus one relation hop at discount "
            f"{HOP_DISCOUNT}"
        )
    else:
        definition = (
            "the deterministic `new` ledger arm (`build_new_arm` over replayed "
            f"completions), plus one relation hop at discount {HOP_DISCOUNT}"
        )
    if not using_recording and importer_output is None:
        return ArmResult(
            name="B",
            definition=definition,
            scores=None,
            note=(
                "no importer-output directory supplied, so the replayed completions "
                "the ledger arm needs are absent; reported as unavailable"
            ),
        )

    try:
        from agentic_kg.migration.config import MigrationConfig
        from agentic_kg.migration.ingestion import (
            ShadowStores,
            importer_replay_client,
            replay_client_from_file,
            run_shadow_ingestion,
        )
        from agentic_kg.migration.ingestion._contracts import ReplayMiss
        from agentic_kg.migration.ingestion.arm_export import as_arm_payload, to_arm_papers
        from agentic_kg.migration.ingestion.corpus import SLUG_TO_IMPORTER_FILE, CorpusPaper

        # The evaluation stack imports ``kg_eval`` unguarded, and the guard in
        # ``tests/migration/test_evaluation_suite_runs.py`` forbids a *static*
        # import of it from the default path. A runtime import is the documented
        # escape hatch (the same one ``migration/imports.py`` uses), so a
        # no-extras install can import this module and still get an honest null
        # from arm B instead of a broken package.
        adapter = importlib.import_module("agentic_kg.migration.evaluation.adapter")
        arms = importlib.import_module("agentic_kg.migration.evaluation.arms")
        corpus_module = importlib.import_module("agentic_kg.migration.evaluation.corpus")
        PAPER_DOIS = corpus_module.PAPER_DOIS
        ArmEntity = corpus_module.ArmEntity
        ArmPaper = corpus_module.ArmPaper
        build_surface_index = adapter.build_surface_index
        build_new_arm = arms.build_new_arm
        BuiltArm = arms.BuiltArm
    except ImportError as exc:  # pragma: no cover - depends on the install
        return ArmResult(
            name="B",
            definition=definition,
            scores=None,
            note=f"the optional migration extra is not installed: {exc}",
        )

    importer_dir = Path(importer_output) if importer_output is not None else None
    papers: list[CorpusPaper] = []
    for slug in sorted(corpus):
        if slug not in SLUG_TO_IMPORTER_FILE or slug not in PAPER_DOIS:
            return ArmResult(
                name="B",
                definition=definition,
                scores=None,
                note=(
                    f"{slug!r} has no committed importer output or DOI, so the ledger "
                    "arm cannot be replayed for it; reported as unavailable"
                ),
            )
        text_path = Path(f"paper_{slug}.txt")
        filename = SLUG_TO_IMPORTER_FILE[slug]
        importer_path = (
            importer_dir / filename if importer_dir is not None else Path(filename)
        )
        if not using_recording and not importer_path.is_file():
            return ArmResult(
                name="B",
                definition=definition,
                scores=None,
                note=(
                    f"replay fixture for {slug!r} is missing from the importer-output "
                    "directory; reported as unavailable"
                ),
            )
        papers.append(
            CorpusPaper(
                slug=slug,
                doi=PAPER_DOIS[slug],
                title=slug,
                year=None,
                text_path=text_path,
                importer_path=importer_path,
                text=corpus[slug],
            )
        )

    client = (
        replay_client_from_file(recording_path)
        if recording_path is not None
        else importer_replay_client(papers)
    )
    doi_to_slug = {paper.doi.casefold(): paper.slug for paper in papers}
    stores = ShadowStores.in_memory()
    try:
        shadow = run_shadow_ingestion(
            papers,
            config=MigrationConfig(use_kgis_ingestion=True, use_kgcs_resolution=False),
            client=client,
            stores=stores,
            include_papers=False,
        )
    finally:
        stores.close()
    replay_misses = [f for f in shadow.report.failures if "ReplayMiss" in f]
    if replay_misses:
        raise ReplayMiss(
            f"extraction recording misses {len(replay_misses)} prompt(s): "
            + "; ".join(replay_misses[:3])
        )

    shadow_papers = to_arm_papers(
        [*shadow.paper_candidates, *shadow.candidates], doi_to_slug=doi_to_slug
    )
    arm_papers = tuple(
        ArmPaper(
            slug=payload["slug"],
            status=payload["status"],
            entities=tuple(ArmEntity(**entity) for entity in payload["entities"]),
            citations=tuple(payload["citations"]),
        )
        for payload in as_arm_payload(shadow_papers)
    )
    built = build_new_arm(
        arm_papers,
        build_surface_index(()),
        graded_slugs=frozenset(doi_to_slug.values()),
    )
    if not isinstance(built, BuiltArm):
        return ArmResult(name="B", definition=definition, scores=None, note=built.reason)

    data = _graph_arm_data(built.output, passages_by_slug)
    coverage = {
        "papers_with_candidates": sorted(data.candidate_papers),
        "papers": sorted(corpus),
        "client": "recording" if using_recording else "importer_replay",
    }
    if recording_path is not None:
        coverage["recording"] = recording_path.name
        summary = _load_recording_summary(recording_path)
        if summary:
            coverage["recording_summary"] = summary
        if recording_run_id:
            coverage["recording_run_id"] = recording_run_id
    return score_graph_arm(
        question_set, passages_by_slug, data, k=k, coverage=coverage
    )


def _graph_arm_data(
    output: Any, passages_by_slug: Mapping[str, Sequence[Passage]]
) -> GraphArmData:
    """Turn a built ledger arm into candidate texts, grounding and relation edges."""
    evidence = dict(output.evidence)
    candidate_texts: dict[str, str] = {}
    candidate_passages: dict[str, tuple[str, ...]] = {}
    candidate_papers: set[str] = set()
    reference_to_candidate: dict[str, str] = {}

    for candidate in output.candidates:
        entity_type = getattr(candidate, "entity_type", None)
        if entity_type is None:
            continue
        display_name = getattr(candidate, "display_name", None) or ""
        alias_keys = [alias.key for alias in getattr(candidate, "aliases", ())]
        text = " ".join(part for part in (display_name, *alias_keys) if part)
        candidate_texts[candidate.candidate_id] = text

        fragments: list[str] = []
        for reference in getattr(candidate, "evidence_refs", ()):
            item = evidence.get(reference.evidence_id)
            if item is None:
                continue
            locator = getattr(item, "source_locator", "") or ""
            slug = locator.split(":", 1)[1] if locator.startswith("paper:") else ""
            if slug:
                candidate_papers.add(slug)
            passage = _locate_passage(
                    passages_by_slug.get(slug, ()), getattr(item, "content", None)
                )
            if passage is not None:
                fragments.append(passage.fragment)
        candidate_passages[candidate.candidate_id] = tuple(sorted(set(fragments)))

        for reference in getattr(candidate, "aliases", ()):
            reference_to_candidate.setdefault(reference.render(), candidate.candidate_id)

    relations: list[tuple[str, str]] = []
    for candidate in output.candidates:
        subject = getattr(candidate, "subject", None)
        obj = getattr(candidate, "object", None)
        if subject is None or obj is None:
            continue
        source = reference_to_candidate.get(subject.render())
        target = reference_to_candidate.get(obj.render())
        if source is not None and target is not None:
            relations.append((source, target))

    return GraphArmData(
        candidate_texts=candidate_texts,
        candidate_passages=candidate_passages,
        relations=tuple(sorted(set(relations))),
        candidate_papers=frozenset(candidate_papers),
    )


def reciprocal_rank_fusion(
    ranking_a: Sequence[str], ranking_b: Sequence[str], *, rrf_k: int = RRF_K
) -> list[str]:
    """Reciprocal rank fusion of two rankings, order-independent by construction."""
    fused: dict[str, float] = {}
    for ranking in (ranking_a, ranking_b):
        for rank, fragment in enumerate(ranking, start=1):
            fused[fragment] = fused.get(fragment, 0.0) + 1.0 / (rrf_k + rank)
    return sorted(fused, key=lambda fragment: (-fused[fragment], fragment))


def arm_fused(
    question_set: QuestionSet,
    arm_a: ArmResult,
    arm_b: ArmResult,
    *,
    k: int = DEFAULT_K,
) -> ArmResult:
    """Arm C: RRF of A and B."""
    definition = f"reciprocal rank fusion of A and B (k={RRF_K})"
    if not arm_a.available or not arm_b.available:
        return ArmResult(
            name="C",
            definition=definition,
            scores=None,
            note="fusion needs both A and B; at least one is unavailable",
        )
    assert arm_a.scores is not None and arm_b.scores is not None
    scores: dict[str, dict[str, float]] = {}
    for question in question_set.questions:
        ranking_a = rank_from_scores(arm_a.scores[question.id], k)
        ranking_b = rank_from_scores(arm_b.scores[question.id], k)
        fused: dict[str, float] = {}
        for ranking in (ranking_a, ranking_b):
            for rank, fragment in enumerate(ranking, start=1):
                fused[fragment] = fused.get(fragment, 0.0) + 1.0 / (RRF_K + rank)
        scores[question.id] = fused
    return ArmResult(name="C", definition=definition, scores=scores)


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------


def _recall_at(ranking: Sequence[str], relevant: set[str], cutoff: int) -> float:
    if not relevant:
        raise ValueError("recall has no denominator")
    hits = sum(1 for item in ranking[:cutoff] if item in relevant)
    return hits / len(relevant)


def _mrr(ranking: Sequence[str], relevant: set[str]) -> float:
    for rank, item in enumerate(ranking, start=1):
        if item in relevant:
            return 1.0 / rank
    return 0.0


def _ndcg_at(ranking: Sequence[str], relevant: set[str], cutoff: int) -> float:
    if not relevant:
        raise ValueError("nDCG has no denominator")
    dcg = sum(
        1.0 / math.log2(rank + 1)
        for rank, item in enumerate(ranking[:cutoff], start=1)
        if item in relevant
    )
    ideal = sum(
        1.0 / math.log2(rank + 1)
        for rank in range(1, min(len(relevant), cutoff) + 1)
    )
    return dcg / ideal if ideal else 0.0


def question_metrics(
    ranking: Sequence[str], relevant: set[str], *, cutoffs: Sequence[int], ndcg_cutoff: int
) -> dict[str, float]:
    """The four spec metrics for one question and one level."""
    values = {
        f"recall@{cutoff}": _recall_at(ranking, relevant, cutoff) for cutoff in cutoffs
    }
    values["mrr"] = _mrr(ranking, relevant)
    values[f"ndcg@{ndcg_cutoff}"] = _ndcg_at(ranking, relevant, ndcg_cutoff)
    return values


def _metric(value: float | None, n: int, note: str | None = None) -> dict[str, Any]:
    return {
        "value": value,
        "n": n,
        "sufficient": value is not None,
        "note": note,
    }


def _mean_metric(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return _metric(None, 0, "no questions contributed a denominator")
    return _metric(sum(values) / len(values), len(values))


def _percentile(values: Sequence[float], fraction: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = fraction * (len(ordered) - 1)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _paired_difference(
    arm_values: Mapping[str, float],
    base_values: Mapping[str, float],
    *,
    seed: int,
    resamples: int,
) -> dict[str, Any]:
    ids = sorted(set(arm_values) & set(base_values))
    differences = [arm_values[question_id] - base_values[question_id] for question_id in ids]
    if not differences:
        return {
            "mean": None,
            "ci_low": None,
            "ci_high": None,
            "n": 0,
            "note": "no paired questions",
        }
    mean = sum(differences) / len(differences)
    if len(differences) < 2 or resamples < MIN_CI_RESAMPLES:
        return {
            "mean": mean,
            "ci_low": None,
            "ci_high": None,
            "n": len(differences),
            "note": (
                f"{len(differences)} paired questions / {resamples} resamples; "
                "interval withheld"
            ),
        }
    generator = random.Random(seed)
    samples: list[float] = []
    for _ in range(resamples):
        total = 0.0
        for _ in range(len(differences)):
            total += differences[generator.randrange(len(differences))]
        samples.append(total / len(differences))
    return {
        "mean": mean,
        "ci_low": _percentile(samples, 0.025),
        "ci_high": _percentile(samples, 0.975),
        "n": len(differences),
        "note": None,
    }


def _paper_ranking(
    passage_ranking: Sequence[str], passage_to_paper: Mapping[str, str]
) -> list[str]:
    seen: list[str] = []
    for fragment in passage_ranking:
        paper = passage_to_paper.get(fragment)
        if paper is not None and paper not in seen:
            seen.append(paper)
    return seen


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


def _metric_names(cutoffs: Sequence[int], ndcg_cutoff: int) -> list[str]:
    return [f"recall@{cutoff}" for cutoff in cutoffs] + ["mrr", f"ndcg@{ndcg_cutoff}"]


def _level_metrics(
    questions: Sequence[Question],
    relevant: Mapping[str, set[str]],
    rankings: Mapping[str, Mapping[str, Sequence[str]]],
    metrics: Sequence[str],
    *,
    cutoffs: Sequence[int],
    ndcg_cutoff: int,
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for arm_name, arm_rankings in rankings.items():
        if arm_rankings is None:
            continue
        per_metric: dict[str, list[float]] = {metric: [] for metric in metrics}
        for question in questions:
            denominator = relevant.get(question.id, set())
            if not denominator:
                continue
            values = question_metrics(
                arm_rankings[question.id],
                denominator,
                cutoffs=cutoffs,
                ndcg_cutoff=ndcg_cutoff,
            )
            for metric in metrics:
                per_metric[metric].append(values[metric])
        result[arm_name] = {metric: _mean_metric(per_metric[metric]) for metric in metrics}
    return result


def _per_question_values(
    questions: Sequence[Question],
    relevant: Mapping[str, set[str]],
    rankings: Mapping[str, Sequence[str]],
    metric: str,
    *,
    cutoffs: Sequence[int],
    ndcg_cutoff: int,
) -> dict[str, float]:
    values: dict[str, float] = {}
    for question in questions:
        denominator = relevant.get(question.id, set())
        if not denominator:
            continue
        per_question = question_metrics(
            rankings[question.id], denominator, cutoffs=cutoffs, ndcg_cutoff=ndcg_cutoff
        )
        values[question.id] = per_question[metric]
    return values


def build_report(
    question_set: QuestionSet,
    corpus: Mapping[str, str],
    passages_by_slug: Mapping[str, Sequence[Passage]],
    arms: Sequence[ArmResult],
    *,
    commit: str,
    k: int = DEFAULT_K,
    seed: int = DEFAULT_SEED,
    resamples: int = DEFAULT_RESAMPLES,
) -> dict[str, Any]:
    """Assemble the JSON report from scored arms.  Pure function of its inputs."""
    cutoffs = tuple(sorted(set((*RECALL_CUTOFFS, k))))
    metric_names = _metric_names(cutoffs, NDCG_CUTOFF)
    spans = gold_spans(question_set, corpus)

    answerable = list(question_set.answerable)
    relevant_passages_by_question: dict[str, set[str]] = {}
    relevant_papers_by_question: dict[str, set[str]] = {}
    for question in answerable:
        relevant_passages_by_question[question.id] = relevant_passages(
            spans[question.id], passages_by_slug
        )
        if not relevant_passages_by_question[question.id]:
            raise ValueError(
                f"{question.id}: no passage overlaps its gold quotes by half the quote "
                "length; chunking lost a gold quote"
            )
        relevant_papers_by_question[question.id] = set(question.papers)

    passage_to_paper = {
        passage.fragment: passage.doc_slug for passage in all_passages(passages_by_slug)
    }

    passage_rankings: dict[str, dict[str, Sequence[str]]] = {}
    paper_rankings: dict[str, dict[str, Sequence[str]]] = {}
    for arm in arms:
        if not arm.available:
            passage_rankings[arm.name] = None  # type: ignore[assignment]
            paper_rankings[arm.name] = None  # type: ignore[assignment]
            continue
        assert arm.scores is not None
        passage_rankings[arm.name] = {
            question.id: rank_from_scores(arm.scores.get(question.id, {}), k)
            for question in answerable
        }
        paper_rankings[arm.name] = {
            question.id: _paper_ranking(
                passage_rankings[arm.name][question.id], passage_to_paper
            )
            for question in answerable
        }

    by_kind: dict[str, dict[str, dict[str, Any]]] = {"passage": {}, "paper": {}}
    for kind in ANSWERABLE_KINDS:
        kind_questions = [question for question in answerable if question.kind == kind]
        if not kind_questions:
            continue
        by_kind["passage"][kind] = _level_metrics(
            kind_questions,
            relevant_passages_by_question,
            passage_rankings,
            metric_names,
            cutoffs=cutoffs,
            ndcg_cutoff=NDCG_CUTOFF,
        )
        by_kind["paper"][kind] = _level_metrics(
            kind_questions,
            relevant_papers_by_question,
            paper_rankings,
            metric_names,
            cutoffs=cutoffs,
            ndcg_cutoff=NDCG_CUTOFF,
        )

    paired: dict[str, dict[str, dict[str, Any]]] = {"passage": {}, "paper": {}}
    for level, relevant, rankings in (
        ("passage", relevant_passages_by_question, passage_rankings),
        ("paper", relevant_papers_by_question, paper_rankings),
    ):
        for arm_name, base_name in (("C", "A"), ("B", "A")):
            arm_ranking = rankings.get(arm_name)
            base_ranking = rankings.get(base_name)
            if arm_ranking is None or base_ranking is None:
                paired[level][f"{arm_name}-{base_name}"] = {
                    metric: {
                        "mean": None,
                        "ci_low": None,
                        "ci_high": None,
                        "n": 0,
                        "note": f"arm {arm_name} or {base_name} is unavailable",
                    }
                    for metric in metric_names
                }
                continue
            block: dict[str, dict[str, Any]] = {}
            for metric in metric_names:
                arm_values = _per_question_values(
                    answerable,
                    relevant,
                    arm_ranking,
                    metric,
                    cutoffs=cutoffs,
                    ndcg_cutoff=NDCG_CUTOFF,
                )
                base_values = _per_question_values(
                    answerable,
                    relevant,
                    base_ranking,
                    metric,
                    cutoffs=cutoffs,
                    ndcg_cutoff=NDCG_CUTOFF,
                )
                block[metric] = _paired_difference(
                    arm_values, base_values, seed=seed, resamples=resamples
                )
            paired[level][f"{arm_name}-{base_name}"] = block

    unanswerable: list[dict[str, Any]] = []
    for question in question_set.unanswerable:
        top_scores: dict[str, Any] = {}
        for arm in arms:
            if not arm.available or arm.scores is None:
                top_scores[arm.name] = None
                continue
            scores = arm.scores.get(question.id, {})
            top_scores[arm.name] = max(scores.values()) if scores else 0.0
        unanswerable.append({"id": question.id, "top_score": top_scores})

    arm_definitions = {
        arm.name: {
            "definition": arm.definition,
            "available": arm.available,
            "note": arm.note,
            "coverage": arm.coverage,
        }
        for arm in arms
    }

    return {
        "schema": 1,
        "design_note": DESIGN_NOTE,
        "feature_spec": FEATURE_SPEC,
        "commit": commit,
        "questions": {
            "version": question_set.version,
            "status": question_set.status,
            "sha256": question_set.sha256,
            "provisional": question_set.provisional,
            "total": len(question_set.questions),
            "answerable": len(question_set.answerable),
            "unanswerable": len(question_set.unanswerable),
            "kinds": dict(sorted(Counter(q.kind for q in question_set.questions).items())),
        },
        "seed": seed,
        "k": k,
        "resamples": resamples,
        "bm25": {"k1": BM25_K1, "b": BM25_B},
        "rrf_k": RRF_K,
        "hop_discount": HOP_DISCOUNT,
        "corpus": {
            "papers": len(passages_by_slug),
            "passages": sum(len(items) for items in passages_by_slug.values()),
            "per_paper": {
                slug: len(items) for slug, items in sorted(passages_by_slug.items())
            },
        },
        "arms": arm_definitions,
        "gold_spans": {
            question_id: [
                {"paper": paper, "start": start, "end": end}
                for paper, start, end in spans[question_id]
            ]
            for question_id in sorted(spans)
        },
        "metrics": {
            "passage": _level_metrics(
                answerable,
                relevant_passages_by_question,
                passage_rankings,
                metric_names,
                cutoffs=cutoffs,
                ndcg_cutoff=NDCG_CUTOFF,
            ),
            "paper": _level_metrics(
                answerable,
                relevant_papers_by_question,
                paper_rankings,
                metric_names,
                cutoffs=cutoffs,
                ndcg_cutoff=NDCG_CUTOFF,
            ),
        },
        "by_kind": by_kind,
        "paired": paired,
        "unanswerable": unanswerable,
        "metric_names": metric_names,
    }


def run_baseline(
    question_set: QuestionSet,
    corpus: Mapping[str, str],
    passages_by_slug: Mapping[str, Sequence[Passage]],
    *,
    commit: str,
    importer_output: Path | str | None = None,
    graph_recording: Path | str | None = None,
    recording_run_id: str | None = None,
    k: int = DEFAULT_K,
    seed: int = DEFAULT_SEED,
    resamples: int = DEFAULT_RESAMPLES,
) -> dict[str, Any]:
    """Score A, B and C and assemble the report."""
    arm_a = arm_full_text(question_set, passages_by_slug, k=k)
    arm_b = build_graph_arm(
        question_set,
        corpus,
        passages_by_slug,
        importer_output=importer_output,
        graph_recording=graph_recording,
        recording_run_id=recording_run_id,
        k=k,
    )
    arm_c = arm_fused(question_set, arm_a, arm_b, k=k)
    return build_report(
        question_set,
        corpus,
        passages_by_slug,
        (arm_a, arm_b, arm_c),
        commit=commit,
        k=k,
        seed=seed,
        resamples=resamples,
    )


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------


def _fmt_metric(block: Mapping[str, Any] | None) -> str:
    if block is None:
        return "n/a"
    if block.get("value") is None:
        note = block.get("note") or "insufficient"
        return f"insufficient ({note})"
    return f"{block['value']:.3f} (n={block['n']})"


def _fmt_pair(block: Mapping[str, Any] | None) -> str:
    if block is None:
        return "n/a"
    if block.get("mean") is None:
        note = block.get("note") or "insufficient"
        return f"insufficient ({note})"
    mean = block["mean"]
    low, high = block.get("ci_low"), block.get("ci_high")
    if low is None or high is None:
        return f"{mean:+.3f} (interval withheld; n={block['n']})"
    return f"{mean:+.3f} [{low:+.3f}, {high:+.3f}] (n={block['n']})"


def _metric_table(report: Mapping[str, Any], level: str, title: str) -> list[str]:
    metric_names = report["metric_names"]
    arm_names = [arm for arm in ("A", "B", "C") if arm in report["metrics"][level]]
    lines = [f"### {title}", ""]
    lines.append("| metric | " + " | ".join(f"arm {arm}" for arm in arm_names) + " |")
    lines.append("|---|" + "---|" * len(arm_names))
    for metric in metric_names:
        cells = [
            _fmt_metric(report["metrics"][level].get(arm, {}).get(metric))
            for arm in arm_names
        ]
        lines.append(f"| {metric} | " + " | ".join(cells) + " |")
    lines.append("")
    return lines


def _kind_table(report: Mapping[str, Any], level: str, kind: str) -> list[str]:
    metric_names = report["metric_names"]
    block = report["by_kind"][level].get(kind)
    if block is None:
        return []
    arm_names = [arm for arm in ("A", "B", "C") if arm in block]
    lines = [f"#### {kind} ({level})", ""]
    lines.append("| metric | " + " | ".join(f"arm {arm}" for arm in arm_names) + " |")
    lines.append("|---|" + "---|" * len(arm_names))
    for metric in metric_names:
        cells = [_fmt_metric(block.get(arm, {}).get(metric)) for arm in arm_names]
        lines.append(f"| {metric} | " + " | ".join(cells) + " |")
    lines.append("")
    return lines


def _paired_table(report: Mapping[str, Any], level: str) -> list[str]:
    metric_names = report["metric_names"]
    pairs = report["paired"][level]
    pair_names = [pair for pair in ("C-A", "B-A") if pair in pairs]
    lines = [f"### Paired differences, {level} level", ""]
    lines.append("| metric | " + " | ".join(pair_names) + " |")
    lines.append("|---|" + "---|" * len(pair_names))
    for metric in metric_names:
        cells = [_fmt_pair(pairs[pair].get(metric)) for pair in pair_names]
        lines.append(f"| {metric} | " + " | ".join(cells) + " |")
    lines.append("")
    return lines


def _recording_block(coverage: Mapping[str, Any]) -> list[str]:
    summary = coverage.get("recording_summary") or {}
    run_id = coverage.get("recording_run_id")
    if not summary and not run_id:
        return []
    lines = ["### Recording details", ""]
    if run_id:
        lines.append(f"- Workflow run: `{run_id}`")
    if summary.get("model"):
        effort = summary.get("reasoning_effort")
        suffix = f" (reasoning effort `{effort}`)" if effort else ""
        lines.append(f"- Model: `{summary['model']}`{suffix}")
    if summary.get("actual_cost_usd") is not None:
        lines.append(f"- Recorded cost: `${summary['actual_cost_usd']}`")
    if summary.get("utc_time"):
        lines.append(f"- Recorded at: `{summary['utc_time']}`")
    if summary.get("calls") is not None:
        responses = summary.get("responses", summary.get("calls"))
        lines.append(f"- Calls: {summary.get('calls')} ({responses} responses)")
    if summary.get("papers") is not None:
        lines.append(f"- Papers recorded: {summary['papers']}")
    if summary.get("input_tokens") is not None or summary.get("output_tokens") is not None:
        lines.append(
            f"- Tokens: {summary.get('input_tokens', 'n/a')} input / "
            f"{summary.get('output_tokens', 'n/a')} output"
        )
    if summary.get("git_sha"):
        lines.append(f"- Recorded on commit: `{summary['git_sha']}`")
    lines.append("")
    return lines


def _d87_reading(report: Mapping[str, Any]) -> str:
    block = report["paired"]["passage"].get("C-A", {}).get(f"ndcg@{NDCG_CUTOFF}", {})
    paper_block = report["paired"]["paper"].get("C-A", {}).get(f"ndcg@{NDCG_CUTOFF}", {})
    mean = block.get("mean")
    low, high = block.get("ci_low"), block.get("ci_high")
    paper_mean = paper_block.get("mean")
    paper_low, paper_high = paper_block.get("ci_low"), paper_block.get("ci_high")

    if mean is None or low is None or high is None:
        reading = (
            "**D-8.7 reading:** the fused-vs-full-text nDCG@10 difference cannot be "
            "bounded on this run (an interval is unavailable), so there is no measured "
            "gain to justify the expensive layers."
        )
    elif low <= 0.0 <= high:
        reading = (
            f"**D-8.7 reading:** the fused arm's nDCG@10 gain over full text is not "
            f"distinguishable from zero on this draft set (passage level mean "
            f"{mean:+.3f}, 95% interval [{low:+.3f}, {high:+.3f}] includes 0). Per "
            "D-8.7, item 3 proceeds only as far as its shadow phase, and items 4b and 9 "
            "stay parked until a larger corpus is measured."
        )
    elif high < 0.0:
        reading = (
            f"**D-8.7 reading:** the fused arm is worse than full text on nDCG@10 and "
            f"the difference excludes zero (passage level mean {mean:+.3f}, 95% interval "
            f"[{low:+.3f}, {high:+.3f}]). There is no measured gain to build on, so the "
            "premise for spending on the later schema layers is absent: item 3 does not "
            "proceed past its shadow phase and items 4b and 9 stay parked."
        )
    else:
        reading = (
            f"**D-8.7 reading:** the fused arm's nDCG@10 is higher than full text with an "
            f"interval that excludes zero (passage level mean {mean:+.3f}, 95% interval "
            f"[{low:+.3f}, {high:+.3f}]). The measured gain justifies the shadow phase; "
            "it does not by itself justify the later schema layers."
        )

    if paper_mean is not None and paper_low is not None and paper_high is not None:
        reading += (
            f" At paper level the C−A nDCG@10 difference is {paper_mean:+.3f} "
            f"(95% interval [{paper_low:+.3f}, {paper_high:+.3f}])."
        )
    if report["questions"]["provisional"]:
        reading += " The set is still provisional, so the reading is provisional too."
    return reading


def render_markdown(report: Mapping[str, Any]) -> str:
    """Render the derived-view Markdown for a JSON report."""
    questions = report["questions"]
    heading = (
        "# Retrieval baseline — provisional"
        if questions["provisional"]
        else "# Retrieval baseline"
    )
    lines: list[str] = [
        "---",
        "title: Retrieval baseline",
        "nav_exclude: true",
        f"design_note: {json.dumps(report['design_note'], ensure_ascii=False)}",
        f"feature_spec: {json.dumps(report['feature_spec'], ensure_ascii=False)}",
        "---",
        "",
        heading,
        "",
        f"Projection of the design note **{report['design_note']}**.",
        f"Feature spec: **{report['feature_spec']}**.",
        "Derived view in the Artifacts directory (evaluation section). The JSON report is a "
        "build artifact and is not committed.",
        "",
    ]
    if questions["provisional"]:
        lines += [
            "> **Provisional.** The question set's status is "
            f"`{questions['status']}`, so every number below is provisional until the "
            "owner approves and freezes it (D-8.2).",
            "",
        ]
    lines += [
        f"- Commit: `{report['commit']}`",
        f"- Question set: version `{questions['version']}`, status `{questions['status']}`",
        f"- Question-set SHA-256: `{questions['sha256']}`",
        f"- Questions: {questions['total']} total, {questions['answerable']} answerable, "
        f"{questions['unanswerable']} unanswerable",
        f"- Seed: `{report['seed']}`; k: `{report['k']}`; bootstrap resamples: "
        f"`{report['resamples']}`",
        f"- Corpus: {report['corpus']['papers']} papers, "
        f"{report['corpus']['passages']} passages",
        "",
        "## Arms",
        "",
    ]
    for name in ("A", "B", "C"):
        arm = report["arms"].get(name)
        if arm is None:
            continue
        suffix = "" if arm["available"] else f" — **unavailable**: {arm['note']}"
        lines.append(f"- **Arm {name}** ({arm['definition']}){suffix}")
    lines += [
        "",
        "Arm B is graded on ledger-level candidates, not the canonical graph (D-8.5). "
        "There is no dense arm (D-8.4) and no pass threshold (D-8.6). Unanswerable "
        "questions are excluded from ranking metrics and reported separately (D-8.3).",
        "",
    ]
    coverage = (report["arms"].get("B") or {}).get("coverage")
    if coverage:
        covered = coverage.get("papers_with_candidates") or []
        papers = coverage.get("papers") or []
        if coverage.get("client") == "recording":
            lines += [
                f"Arm B had ledger candidates for {len(covered)} of {len(papers)} papers "
                f"({', '.join(covered) if covered else 'none'}). Arm B's completions came "
                f"from the committed live extraction recording "
                f"`{coverage.get('recording', '')}`; no legacy-importer replay was used.",
                "",
            ]
            lines += _recording_block(coverage)
        else:
            lines += [
                f"Arm B had ledger candidates for {len(covered)} of {len(papers)} papers "
                f"({', '.join(covered) if covered else 'none'}); the replay fixture is a stub "
                "for the rest, which depresses arm B honestly rather than silently.",
                "",
            ]
    lines += [
        "## Passage-level metrics",
        "",
    ]
    lines += _metric_table(report, "passage", "All answerable questions")
    lines += _metric_table(report, "paper", "Paper level")
    lines += ["## By question kind", ""]
    for kind in ANSWERABLE_KINDS:
        lines += _kind_table(report, "passage", kind)
    lines += ["## Paired differences", ""]
    lines += _paired_table(report, "passage")
    lines += _paired_table(report, "paper")
    lines += ["## Unanswerable questions", ""]
    lines.append("| question | " + " | ".join(f"top score {arm}" for arm in ("A", "B", "C")) + " |")
    lines.append("|---|" + "---|" * 3)
    for row in report["unanswerable"]:
        values = [
            "n/a" if row["top_score"].get(arm) is None else f"{row['top_score'][arm]:.3f}"
            for arm in ("A", "B", "C")
        ]
        lines.append(f"| {row['id']} | " + " | ".join(values) + " |")
    lines += ["", "## Decision", "", _d87_reading(report), ""]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _git_commit() -> str:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return completed.stdout.strip() or "unknown"


def _write_json(path: Path, report: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _write_markdown(path: Path, report: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_markdown(report), encoding="utf-8")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agentic_kg.evaluation.retrieval_baseline",
        description=__doc__,
    )
    parser.add_argument("--questions", required=True, help="questions.v1.yml")
    parser.add_argument("--corpus", required=True, help="directory of paper_<slug>.txt")
    parser.add_argument(
        "--importer-output",
        help="importer-output fixtures the arm B replay reads; omit to report arm B unavailable",
    )
    parser.add_argument(
        "--graph-recording",
        help=(
            "committed live-model extraction recording for arm B; takes precedence "
            "over --importer-output and raises ReplayMiss on an unrecorded prompt"
        ),
    )
    parser.add_argument("--k", type=int, default=DEFAULT_K, help="ranking cutoff (default 10)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="bootstrap seed (default 0)")
    parser.add_argument(
        "--resamples", type=int, default=DEFAULT_RESAMPLES, help="bootstrap resamples"
    )
    parser.add_argument(
        "--recording-run-id",
        help="workflow run id that produced --graph-recording, stamped in the report",
    )
    parser.add_argument("--out-json", required=True, help="JSON report destination")
    parser.add_argument("--out-md", required=True, help="Markdown report destination")
    parser.add_argument("--commit", help="commit to stamp (default: git rev-parse HEAD)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        if args.k < 1:
            raise ValueError("--k must be at least 1")
        if args.resamples < 1:
            raise ValueError("--resamples must be at least 1")
        corpus = load_corpus_texts(args.corpus)
        question_set = load_questions(args.questions, corpus)
        passages_by_slug = build_passages(corpus)
        report = run_baseline(
            question_set,
            corpus,
            passages_by_slug,
            commit=args.commit or _git_commit(),
            importer_output=args.importer_output,
            graph_recording=args.graph_recording,
            recording_run_id=args.recording_run_id,
            k=args.k,
            seed=args.seed,
            resamples=args.resamples,
        )
        _write_json(Path(args.out_json), report)
        _write_markdown(Path(args.out_md), report)
    except (ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())


__all__ = [
    "ANSWERABLE_KINDS",
    "ArmResult",
    "BM25Index",
    "DEFAULT_K",
    "DEFAULT_SEED",
    "DESIGN_NOTE",
    "FEATURE_SPEC",
    "GoldQuote",
    "GraphArmData",
    "Passage",
    "Question",
    "QuestionSet",
    "all_passages",
    "arm_full_text",
    "arm_fused",
    "build_graph_arm",
    "build_passages",
    "build_report",
    "file_sha256",
    "gold_spans",
    "load_corpus_texts",
    "load_questions",
    "main",
    "normalize_whitespace",
    "normalize_with_offsets",
    "question_metrics",
    "rank_from_scores",
    "reciprocal_rank_fusion",
    "relevant_passages",
    "render_markdown",
    "run_baseline",
    "score_graph_arm",
    "tokenize",
]
