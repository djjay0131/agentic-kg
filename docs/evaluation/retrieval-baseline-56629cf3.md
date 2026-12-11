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

- Commit: `11ebf1ca21278d542bb791fcd872618ca95ab501`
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

Arm B had ledger candidates for 4 of 8 papers (cskg, cskg2, empire, llm_ontology_gen); the replay fixture is a stub for the rest, which depresses arm B honestly rather than silently.

## Passage-level metrics

### All answerable questions

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.796 (n=27) | 0.074 (n=27) | 0.648 (n=27) |
| recall@10 | 0.907 (n=27) | 0.074 (n=27) | 0.907 (n=27) |
| mrr | 0.641 (n=27) | 0.086 (n=27) | 0.385 (n=27) |
| ndcg@10 | 0.686 (n=27) | 0.064 (n=27) | 0.503 (n=27) |

### Paper level

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.944 (n=27) | 0.481 (n=27) | 0.944 (n=27) |
| recall@10 | 0.944 (n=27) | 0.481 (n=27) | 1.000 (n=27) |
| mrr | 0.849 (n=27) | 0.426 (n=27) | 0.691 (n=27) |
| ndcg@10 | 0.861 (n=27) | 0.418 (n=27) | 0.752 (n=27) |

## By question kind

#### single_fact (passage)

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.917 (n=12) | 0.083 (n=12) | 0.750 (n=12) |
| recall@10 | 0.917 (n=12) | 0.083 (n=12) | 0.917 (n=12) |
| mrr | 0.569 (n=12) | 0.028 (n=12) | 0.360 (n=12) |
| ndcg@10 | 0.658 (n=12) | 0.042 (n=12) | 0.495 (n=12) |

#### multi_fact (passage)

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.833 (n=6) | 0.000 (n=6) | 0.833 (n=6) |
| recall@10 | 1.000 (n=6) | 0.000 (n=6) | 1.000 (n=6) |
| mrr | 0.861 (n=6) | 0.000 (n=6) | 0.407 (n=6) |
| ndcg@10 | 0.893 (n=6) | 0.000 (n=6) | 0.554 (n=6) |

#### cross_paper (passage)

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.583 (n=6) | 0.083 (n=6) | 0.417 (n=6) |
| recall@10 | 0.833 (n=6) | 0.083 (n=6) | 0.750 (n=6) |
| mrr | 0.621 (n=6) | 0.167 (n=6) | 0.444 (n=6) |
| ndcg@10 | 0.594 (n=6) | 0.102 (n=6) | 0.471 (n=6) |

#### comparison (passage)

| metric | arm A | arm B | arm C |
|---|---|---|---|
| recall@5 | 0.667 (n=3) | 0.167 (n=3) | 0.333 (n=3) |
| recall@10 | 0.833 (n=3) | 0.167 (n=3) | 1.000 (n=3) |
| mrr | 0.528 (n=3) | 0.333 (n=3) | 0.319 (n=3) |
| ndcg@10 | 0.570 (n=3) | 0.204 (n=3) | 0.500 (n=3) |

## Paired differences

### Paired differences, passage level

| metric | C-A | B-A |
|---|---|---|
| recall@5 | -0.148 [-0.259, -0.056] (n=27) | -0.722 [-0.870, -0.556] (n=27) |
| recall@10 | +0.000 [-0.074, +0.074] (n=27) | -0.833 [-0.963, -0.685] (n=27) |
| mrr | -0.256 [-0.373, -0.120] (n=27) | -0.555 [-0.738, -0.337] (n=27) |
| ndcg@10 | -0.183 [-0.263, -0.077] (n=27) | -0.622 [-0.765, -0.457] (n=27) |

### Paired differences, paper level

| metric | C-A | B-A |
|---|---|---|
| recall@5 | +0.000 [-0.093, +0.111] (n=27) | -0.463 [-0.667, -0.222] (n=27) |
| recall@10 | +0.056 [+0.000, +0.148] (n=27) | -0.463 [-0.667, -0.222] (n=27) |
| mrr | -0.157 [-0.296, -0.006] (n=27) | -0.423 [-0.648, -0.185] (n=27) |
| ndcg@10 | -0.110 [-0.214, +0.007] (n=27) | -0.444 [-0.657, -0.220] (n=27) |

## Unanswerable questions

| question | top score A | top score B | top score C |
|---|---|---|---|
| q28 | 12.098 | 10.167 | 0.016 |
| q29 | 18.937 | 5.450 | 0.016 |
| q30 | 10.742 | 10.167 | 0.031 |

## Decision

**D-8.7 reading:** the fused arm is worse than full text on nDCG@10 and the difference excludes zero (passage level mean -0.183, 95% interval [-0.263, -0.077]). There is no measured gain to build on, so the premise for spending on the later schema layers is absent: item 3 does not proceed past its shadow phase and items 4b and 9 stay parked. At paper level the C−A nDCG@10 difference is -0.110 (95% interval [-0.214, +0.007]). The set is still provisional, so the reading is provisional too.
