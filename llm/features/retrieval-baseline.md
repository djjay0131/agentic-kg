# Feature: Retrieval baseline (item 8 of the research-workflow patterns note)

**Status:** IMPLEMENTED
**Date:** 2026-12-11
**Author:** Implementer (AI-assisted), orchestrated
**Backlog ID:** RB-1 (closes part of D-3 and V-2)
**Design authority:** the design note *agentic-kg — Patterns from an external research-desk
workflow: decisions and plan* (Plans directory, 2026-12-07), §5.1 and decisions D-0.3,
D-0.4, D-8.1–D-8.7.
**Depends On:** the ground-truth-chain question set and paper fixtures; the deterministic
migration-evaluation ledger arm (the optional `migration` extra).

## Problem

The R-3 specification defines an answer-level, model-judged B0/B1/B2 comparison. No
retrieval-only, model-free comparison exists, so backlog D-3 and success criterion V-2 are
"not measured": nobody knows whether graph-based retrieval returns answering passages more
often than plain full-text search over the same papers. Building the later schema layers
(claims, typed edges, standing debates) without that evidence risks spending on layers that
do not improve retrieval.

## Goals

- Measure three retrieval arms over the existing 30-question set and the eight committed
  paper texts, with no model call, no network and no clock.
- Report passage-level and paper-level Recall@5, Recall@10, MRR and nDCG@10, split by
  question kind, with seeded paired-bootstrap intervals for the fused-vs-full-text and
  graph-vs-full-text differences.
- Record the D-8.7 reading: whether the fused arm's nDCG@10 gain over full text is
  distinguishable from zero.
- Resolve directory slots from the governance delta through one small resolver instead of
  transcribing repository paths.

## Non-goals

- No dense retriever (D-8.4). No new dependency.
- No pass threshold and no target number (D-8.6); the exit code never fails on a result.
- No change to the question set, ontology, schema, write path or Terraform. No canonical
  graph arm (D-8.5).
- No agent, no capability grant, no skill or workflow change beyond one manual CI workflow.

## Design

### Components

| # | Component | Where | Notes |
|---|---|---|---|
| C1 | Directory-slot resolver | `agentic_kg.paths` | Walks up to the governance delta's canon-fixed anchor, parses its *Repository Layout* section, returns the declared slots. Ships a CLI that prints the layout as JSON. |
| C2 | Retrieval baseline module | `agentic_kg.evaluation.retrieval_baseline` | Loads and validates `questions.v1.yml`, builds passages, computes the gold passage map, scores A/B/C, aggregates metrics, renders Markdown. Runnable as `python -m agentic_kg.evaluation.retrieval_baseline`. |
| C3 | Passage unit | same module | One `SectionChunker` section region, addressed by `sec:<slug>#chars:<start>-<end>`. The region extends to the next chunk's start so text the segmenter did not claim is not silently orphaned. Relevant when it overlaps a gold quote span by at least half the quote length. Paper-level relevance is the second, easier view. |
| C4 | Arm A — full text | same module | BM25 Okapi (`k1=1.5`, `b=0.75`) over passage text; tokenizer NFKC + casefold + split on non-alphanumerics. Implemented in the module, no new dependency. |
| C5 | Arm B — graph | same module | The deterministic `new` ledger arm (`build_new_arm` over replayed completions) yields candidates and evidence. A passage is scored by BM25 of the question against the texts of the candidates evidenced in it, plus one relation hop at discount `0.5`. Graded on ledger-level candidates, not the canonical graph (D-8.5). |
| C6 | Arm C — fused | same module | Reciprocal rank fusion of A and B, `k=60`. |
| C7 | Metrics and bootstrap | same module | Recall@5, Recall@10, MRR, nDCG@10 at passage and paper level, split by question kind; paired differences C−A and B−A, seeded bootstrap over questions; honest nulls as in `agentic_kg.evaluation.metrics`. Unanswerable questions are excluded from ranking metrics and reported separately as the top score per arm (D-8.3). |
| C8 | Report | Artifacts directory, evaluation section | Derived view named `retrieval-baseline-<questions sha, 8 chars>.md`; its first lines name this spec and the design note, then stamp commit, question-set SHA and status, arm definitions and seed. The JSON is a build artifact and is not committed. |
| C9 | Optional CI | the workflows directory (tool-contract path) | `workflow_dispatch` only; runs the module and uploads the JSON. It does not gate any other check. |

### Path resolution (D-0.3)

The resolver reads the *Repository Layout* section of the governance delta. The delta's own
location is fixed by the governance canon and is the single anchor; every other directory is
read, never transcribed. Package data is located with `importlib.resources` where applicable;
fixture locations reach the module as arguments (the test suite passes its existing fixture
locator, the workflow passes the fixture paths, and the CLI takes `--questions`, `--corpus`
and `--importer-output` with no literal default path).

### Determinism (D-0.4)

No model call, no network, no wall clock. Arm B replays committed completions through a fixed
clock and deterministic ids. The bootstrap is seeded and its unit is the question. Two runs on
the same inputs produce byte-identical JSON (sorted keys; no iteration over unordered sets
without sorting).

## Acceptance criteria

- **AC-1.** The module reuses the existing `questions.v1.yml` from the ground-truth-chain
  fixture set; it writes no new question set (D-8.1). It validates the file with the rules
  `check_questions.py` enforces and rejects invalid input. It stamps the file's SHA-256 and
  `status`; while the status is `draft`, every number is labelled provisional (D-8.2).
- **AC-2.** Passages are section chunks from `SectionChunker`, addressed by
  `sec:<slug>#chars:<start>-<end>`. A passage is relevant when it overlaps a gold quote span
  by at least half the quote length. Paper-level relevance is also reported.
- **AC-3.** Arm A is BM25 Okapi (`k1=1.5`, `b=0.75`) over passage text with a NFKC +
  casefold + non-alphanumeric-split tokenizer, implemented in the module with no new
  dependency.
- **AC-4.** Arm B is built from the deterministic migration-evaluation ledger arm
  (`build_new_arm` over replayed completions), scoring a passage by BM25 of the question
  against the texts of candidates evidenced in it, plus one relation hop at discount `0.5`.
  The report header states that arm B is graded on ledger candidates, not the canonical graph
  (D-8.5).
- **AC-5.** Arm C is reciprocal rank fusion of A and B with `k=60`; fusion is
  order-independent.
- **AC-6.** Metrics over answerable questions are Recall@5, Recall@10, MRR and nDCG@10 at
  passage level and paper level, split by question kind.
- **AC-7.** Paired differences C−A and B−A are reported with a seeded bootstrap over
  questions. A metric with no denominator is an honest null with a reason, never `0.0`.
- **AC-8.** Unanswerable questions are excluded from ranking metrics and reported separately
  as the top score per arm (D-8.3).
- **AC-9.** The CLI takes `--questions`, `--corpus`, `--k` (default 10), `--seed` (default 0),
  `--out-json` and `--out-md`; no argument has a literal default path. It exits non-zero only
  on invalid input, never on a result (D-8.6).
- **AC-10.** The Markdown report is a derived view in the Artifacts directory (evaluation
  section) named `retrieval-baseline-<questions sha, 8 chars>.md`. Its first lines name this
  spec and the design note and stamp commit, question-set SHA and status, arm definitions and
  seed. The JSON is not committed.
- **AC-11.** Deterministic pytest tests cover: two runs produce byte-identical JSON; a
  hand-computed BM25 and metric toy matches; every gold quote maps to a passage; MRR `1.0`
  and `0` are counted not dropped; an empty arm B is an honest null; fusion is
  order-independent; and the resolver reads the slots from the real governance delta.
- **AC-12.** An optional `workflow_dispatch` workflow runs the module and uploads the JSON.
  It gates no other check.
- **AC-13.** No model, network or clock in code or tests; no dense arm (D-8.4); no pass
  threshold (D-8.6); no change to the question set, ontology, schema, write path or Terraform.

## Implementation result (2026-12-11)

The feature is implemented in one PR. The committed report is generated from this PR's own run
over the draft question set; every number in it is provisional.

- Question set: `questions.v1.yml`, SHA-256 `56629cf3f5037daffb01ed2e6e0ba96bb9f370460b8f64c630838c1f08b20afc`,
  status `draft`; 30 questions (27 answerable, 3 unanswerable).
- Corpus: 8 papers, 27 passages.
- Passage-level nDCG@10: arm A 0.686, arm B 0.064, arm C 0.503 (n=27).
- Passage-level MRR: arm A 0.641, arm B 0.086, arm C 0.385.
- Paired C−A nDCG@10: mean −0.183, 95% interval [−0.263, −0.077].
- **D-8.7 reading:** the fused arm is *worse* than full text on nDCG@10 and the interval
  excludes zero, so there is no measured gain to build on. The premise for spending on the
  later schema layers is absent: item 3 does not proceed past its shadow phase and items 4b
  and 9 stay parked. The set is still provisional, so the reading is provisional.
- Arm B is weak on this corpus because the replay fixture only carries ledger candidates for
  four of the eight papers (the others are stubs). That is recorded in the report, not hidden.

## Not done

- No dense arm, no canonical-graph arm, no new question set, no result threshold.
- No change to the deterministic skeleton, ontology, schema, write path or Terraform.

## Live-extraction recording follow-up (2026-12-28)

The provisional report's arm B is weak because `importer_replay_client` carries
ledger candidates for only four of the eight papers. This follow-up adds the
missing recording path without committing a recording or spending in CI on its
own:

- `python -m agentic_kg.migration.ingestion.recording --estimate-only` is
  deterministic and offline; it builds the exact prompts the recording would
  send (shared with `importer_replay_client` through `iter_requests`), counts
  them with the existing estimator, and prices the worst case from the reviewed
  table under `config/`.
- `.github/workflows/record-extraction.yml` is manual-only (`mode` =
  `estimate|record`, `max_usd`). Estimate prints to the job summary and stops;
  record refuses to start above `max_usd`, runs through
  `recording_client(<real client>)`, stops when measured spend passes the cap,
  writes the fixture with `save_recording`, and uploads it with a run summary
  (calls, tokens, cost, model, reasoning effort, git SHA, UTC time). The key is
  fetched in CI by the existing vendor-key reader identity.
- The fixture path resolves through `agentic_kg.paths` to the Artifacts slot's
  `ground-truth/extraction-recording.json`. The retrieval baseline's graph arm
  replays it via `--graph-recording`/`replay_client_from_file` when supplied,
  keeps `importer_replay_client` as the documented fallback, and treats
  `ReplayMiss` as a hard error.

No recording was committed in that change. The owner-authorized recording run
landed afterwards (T89, 2027-01-02):

- Workflow run `53333073504` (`record-extraction.yml`, mode `record`,
  `max_usd=25`) on `c0c962e`: 130 calls over 8 papers with `gpt-6.2-sol`,
  reasoning effort `medium`, 265,858 input / 174,796 output tokens, actual
  cost $2.279676, recorded `2027-01-02T18:11:58Z`.
- The fixture is committed at the path `extraction_recording_path()` resolves
  (`docs/ground-truth/extraction-recording.json`) with its run summary beside it
  as `extraction-recording.summary.json`.
- The baseline was rerun on it with seed 0 and `--graph-recording` (no
  `ReplayMiss`); arm B now has ledger candidates for 8 of 8 papers. The new
  report is [`retrieval-baseline-live-53333073504.md`](../../docs/evaluation/retrieval-baseline-live-53333073504.md);
  the provisional report `retrieval-baseline-56629cf3.md` is unchanged.
- Live passage-level nDCG@10: A 0.686, B 0.497, C 0.651; recall@10: A 0.907,
  B 0.815, C 0.944. Paired C−A nDCG@10 is −0.035 (95% interval [−0.163,
  +0.087], includes 0). Under the D-8.7 reading the gain is not distinguishable
  from zero. The question set is still `draft`, the passages are still 27 coarse
  passages, and one recording is one roll of a non-deterministic model.
- A deterministic offline test asserts the committed recording replays every
  prompt the baseline needs with no `ReplayMiss` and covers all 8 papers.

D-8.7 itself is not applied.
