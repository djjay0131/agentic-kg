---
title: Retrieval baseline
nav_exclude: true
design_note: "agentic-kg — Patterns from an external research-desk workflow: decisions and plan (2026-12-07)"
feature_spec: "Retrieval baseline (retrieval-baseline)"
---

# Retrieval baseline — provisional

Projection of the design note **agentic-kg — Patterns from an external research-desk workflow: decisions and plan (2026-12-07)**.
Feature spec: **Retrieval baseline (retrieval-baseline)**.
Derived view in the Artifacts directory (evaluation section). The JSON report is a build artifact and is not committed.

> **Provisional.** The question set's status is `draft`, so every number below is provisional until the owner approves and freezes it (D-8.2).

- Commit: `c0c962e294700fe331299c97104237dc76ebb611`
- Question set: version `1`, status `draft`
- Question-set SHA-256: `56629cf3f5037daffb01ed2e6e0ba96bb9f370460b8f64c630838c1f08b20afc`
- Questions: 30 total, 27 answerable, 3 unanswerable
- Seed: `0`; k: `10`; bootstrap resamples: `1000`
- Corpus: 8 papers, 27 passages

## Arms

- **Arm A** (BM25 Okapi (k1=1.5, b=0.75) over passage text)
- **Arm B** (BM25 of the question against the texts of ledger candidates evidenced in the passage, plus one relation hop at discount 0.5)
- **Arm C** (reciprocal rank fusion of A and B (k=60))

Arm B is graded on ledger-level candidates, not the canonical graph (D-8.5). There is no dense arm (D-8.4) and no pass threshold (D-8.6). Unanswerable questions are excluded from ranking metrics and reported separately (D-8.3).

Arm B had ledger candidates for 8 of 8 papers (cskg, cskg2, empire, fact_completion, hypothesis_generation, kg_construction_survey, kg_validation_hitl, llm_ontology_gen). Arm B's completions came from the committed live extraction recording `extraction-recording.json`; no legacy-importer replay was used.

### Recording details

- Workflow run: `53333073504`
- Model: `gpt-6.2-sol` (reasoning effort `medium`)
- Recorded cost: `$2.279676`
- Recorded at: `2027-01-02T18:11:58Z`
- Calls: 130 (130 responses)
- Papers recorded: 8
- Tokens: 265858 input / 174796 output
- Recorded on commit: `c0c962e294700fe331299c97104237dc76ebb611`

## Side-by-side with the provisional report

Comparison against [`retrieval-baseline-56629cf3.md`](retrieval-baseline-56629cf3.html) (the legacy-importer replay fixture). The old report is kept unchanged.

| metric | provisional A | live A | provisional B | live B | provisional C | live C |
|---|---|---|---|---|---|---|
| passage recall@10 | 0.907 | 0.907 | 0.074 | 0.815 | 0.907 | 0.944 |
| passage ndcg@10 | 0.686 | 0.686 | 0.064 | 0.497 | 0.503 | 0.651 |
| paper recall@10 | 0.944 | 0.944 | 0.481 | 0.981 | 1.000 | 0.981 |
| paper ndcg@10 | 0.861 | 0.861 | 0.418 | 0.809 | 0.752 | 0.836 |

| paired difference (fused − full text, C−A) | provisional | live |
|---|---|---|
| passage recall@10 | +0.000 [−0.074, +0.074] | +0.037 [−0.037, +0.130] |
| passage ndcg@10 | −0.183 [−0.263, −0.077] | −0.035 [−0.163, +0.087] |
| paper recall@10 | +0.056 [+0.000, +0.148] | +0.037 [+0.000, +0.111] |
| paper ndcg@10 | −0.110 [−0.214, +0.007] | −0.025 [−0.111, +0.061] |

Graph-arm candidate coverage rose from 4 of 8 papers (`cskg`, `cskg2`, `empire`, `llm_ontology_gen`) in the provisional run to 8 of 8 papers in the live run (adding `fact_completion`, `hypothesis_generation`, `kg_construction_survey`, `kg_validation_hitl`).

Caveats that still apply: the question set (`questions.v1.yml`) is `draft`; there are 27 coarse passages over 8 papers; and one recording is one roll of a non-deterministic model, not a repeatable extraction. The provisional report's D-8.7 reading therefore cannot be carried over mechanically; under D-8.7, the live fused-vs-full-text passage nDCG@10 interval includes zero, so the gain is not distinguishable from zero on this draft set.

## Passage-level metrics

### All answerable questions

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.796 (n=27) | 0.611 (n=27) | 0.722 (n=27) |
| recall@10 | 0.907 (n=27) | 0.815 (n=27) | 0.944 (n=27) |
| mrr | 0.641 (n=27) | 0.413 (n=27) | 0.600 (n=27) |
| ndcg@10 | 0.686 (n=27) | 0.497 (n=27) | 0.651 (n=27) |

### Paper level

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.944 (n=27) | 0.870 (n=27) | 0.963 (n=27) |
| recall@10 | 0.944 (n=27) | 0.981 (n=27) | 0.981 (n=27) |
| mrr | 0.849 (n=27) | 0.784 (n=27) | 0.799 (n=27) |
| ndcg@10 | 0.861 (n=27) | 0.809 (n=27) | 0.836 (n=27) |

## By question kind

#### single_fact (passage)

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.917 (n=12) | 0.750 (n=12) | 0.833 (n=12) |
| recall@10 | 0.917 (n=12) | 0.917 (n=12) | 1.000 (n=12) |
| mrr | 0.569 (n=12) | 0.474 (n=12) | 0.541 (n=12) |
| ndcg@10 | 0.658 (n=12) | 0.576 (n=12) | 0.652 (n=12) |

#### multi_fact (passage)

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.833 (n=6) | 0.500 (n=6) | 0.667 (n=6) |
| recall@10 | 1.000 (n=6) | 0.667 (n=6) | 1.000 (n=6) |
| mrr | 0.861 (n=6) | 0.208 (n=6) | 0.514 (n=6) |
| ndcg@10 | 0.893 (n=6) | 0.320 (n=6) | 0.627 (n=6) |

#### cross_paper (passage)

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.583 (n=6) | 0.500 (n=6) | 0.583 (n=6) |
| recall@10 | 0.833 (n=6) | 0.750 (n=6) | 0.833 (n=6) |
| mrr | 0.621 (n=6) | 0.514 (n=6) | 0.688 (n=6) |
| ndcg@10 | 0.594 (n=6) | 0.529 (n=6) | 0.655 (n=6) |

#### comparison (passage)

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.667 (n=3) | 0.500 (n=3) | 0.667 (n=3) |
| recall@10 | 0.833 (n=3) | 0.833 (n=3) | 0.833 (n=3) |
| mrr | 0.528 (n=3) | 0.381 (n=3) | 0.833 (n=3) |
| ndcg@10 | 0.570 (n=3) | 0.473 (n=3) | 0.690 (n=3) |

## Paired differences

### Paired differences, passage level

| metric | C-A | B-A |
|---|---|---|
| recall@5 | -0.074 [-0.241, +0.093] (n=27) | -0.185 [-0.389, +0.037] (n=27) |
| recall@10 | +0.037 [-0.037, +0.130] (n=27) | -0.093 [-0.259, +0.056] (n=27) |
| mrr | -0.041 [-0.205, +0.128] (n=27) | -0.228 [-0.427, -0.026] (n=27) |
| ndcg@10 | -0.035 [-0.163, +0.087] (n=27) | -0.189 [-0.372, -0.009] (n=27) |

### Paired differences, paper level

| metric | C-A | B-A |
|---|---|---|
| recall@5 | +0.019 [-0.056, +0.111] (n=27) | -0.074 [-0.222, +0.074] (n=27) |
| recall@10 | +0.037 [+0.000, +0.111] (n=27) | +0.037 [+0.000, +0.111] (n=27) |
| mrr | -0.049 [-0.167, +0.065] (n=27) | -0.065 [-0.216, +0.086] (n=27) |
| ndcg@10 | -0.025 [-0.111, +0.061] (n=27) | -0.052 [-0.166, +0.074] (n=27) |

## Unanswerable questions

| question | top score A | top score B | top score C |
|---|---|---|---|
| q28 | 12.098 | 21.760 | 0.031 |
| q29 | 18.937 | 18.686 | 0.031 |
| q30 | 10.742 | 18.114 | 0.032 |

## Decision

**D-8.7 reading:** the fused arm's nDCG@10 gain over full text is not distinguishable from zero on this draft set (passage level mean -0.035, 95% interval [-0.163, +0.087] includes 0). Per D-8.7, item 3 proceeds only as far as its shadow phase, and items 4b and 9 stay parked until a larger corpus is measured. At paper level the C−A nDCG@10 difference is -0.025 (95% interval [-0.111, +0.061]). The set is still provisional, so the reading is provisional too.
