# agentic-kg — Patterns from an external research-desk workflow: decisions and plan

Date: 2026-12-07
Status: Proposed (design only; no implementation in this change). Revised 2026-12-07 against
the owner's adoption design for the AI-aware model (§2.1).
Target: `djjay0131/agentic-kg`
Requested by: owner, 2026-12-07. Decisions below were taken without waiting on the owner and are
all open to reversal at review; each one states its reason.

## How to read this note

- **Path convention.** This note names no literal repository path. Directories are named by their
  slot in the governance delta's *Repository Layout* section (Plans directory, Features directory,
  ADR directory, Artifacts directory). Code is named by its Python dotted module
  (`agentic_kg.migration.live`), and data files by their file name and the fixture set they
  belong to. Scripts specified here must resolve the same way (see D-0.3).
- **This note lives in the Plans directory.** It is a control-plane document. Anything it causes
  to be generated (the retrieval report in §5.1) is a derived view in the Artifacts directory and
  must name this note as the document it projects.
- **Scope.** Design note only. Implementation is a separate, delegated step, one feature spec per
  item (Features directory, Constellize specify → implement → verify).

## 1. Source and inputs

**External source (patterns only).** A curation desk published as Markdown stage contracts plus
two Python scripts (`nowucca/nowucca.github.io`, folder `research-workflow`; stages intake, fetch,
plan, write, file, compare, review, publish, synthesize; one hand-edited index file). Read on
2026-12-07 from the public repository.

**Nothing is vendored.** No file, prompt, script or schema is copied. Three of its mechanisms are
rejected by instruction and by design: the hand-edited Markdown index as the system of record, the
cooperative lock file, and gates that resolve themselves on a timeout.

**Inputs not read in full.**

- The owner's review `research-workflow-review.md` (Agentic SE project documents) is not in
  this repository and was not reachable. The nine candidate patterns were taken from the
  request text, which repeats them.
- The adoption design "agentic-kg: adoption design for the AI-aware model" (drafted
  2026-12-03, referred to in the request as the adaptive-seam pilot) is not yet committed here.
  The owner supplied the parts that bear on the nine patterns on 2026-12-07; §2.1 restates
  them and every decision below was revised against them (**D-0.1**).

**What was read in this repository** (at `00c7f1d`): the design authority
(`systemPatterns.md` in the memory bank), ADR-0003 (ontology mapping, candidate / canonical /
projection split), ADR-0004 (opt-in seam), ADR-0008 (nightly pipeline), the R-3 feature spec
(answer with provenance, B0/B1/B2), the backlog, and the code named in §2.

## 2. Current state the decisions rest on

| Area | What exists today | Where |
|---|---|---|
| Node types | Paper, Author, Topic, ResearchConcept, Model, Method, Problem; legacy projection also ProblemMention and ProblemConcept | `agentic_kg.knowledge_graph.models.entities`; `agentic_kg.migration.ingestion.ontology` (`ENTITY_TYPES`) |
| Mention promotion | Legacy: vector match → HIGH auto-link / MEDIUM evaluator / LOW maker–hater–arbiter / human queue. Canonical path (ADR-0003 §2): a mention **is** the candidate, a concept is the resolved identity, `INSTANCE_OF` is merge lineage and identity is a reproducible key (`(doi, section, sha(statement))` for Problem), never a similarity threshold | `agentic_kg.knowledge_graph.auto_linker`, `…concept_matcher`; `agentic_kg.migration.ingestion.identity`; `agentic_kg.migration.curation` |
| Three stores | Candidate ledger (SQLite, `CandidateSink.submit` only) → canonical graph (KGCS executor only) → projection (read-only for API, agents, UI) | `agentic_kg.migration.ingestion.stores`, `agentic_kg.migration.neo4j`, ADR-0003 §1 |
| Taxonomy | Three levels (domain, area, subtopic), 29 seeded names, closed set bound into the extractor's schema per batch; `taxonomy_hash` guards re-ingestion | `agentic_kg.extraction.topic_extractor`, `seed_taxonomy.yml`, `agentic_kg.extraction.taxonomy_hash` |
| Problem relations | EXTENDS, CONTRADICTS (typed: empirical / theoretical / methodological), DEPENDS_ON, REFRAMES declared for the canonical path. The legacy extractor additionally emits SUPERSEDES, SPECIALIZES, GENERALIZES and a similarity-only RELATED_TO; none of those four is in the canonical `RELATION_TYPES` | `agentic_kg.knowledge_graph.models.enums`, `agentic_kg.extraction.relation_extractor`, ontology module |
| Per-run record | `PipelineRun` (queries, totals, deferral reasons, budget, failures) as JSON and as a graph node | `agentic_kg.knowledge_graph.models.pipeline_run`, `agentic_kg.pipeline.report` |
| Per-source record | **None.** Live acquisition returns counters only (`papers_seen`, `skipped_duplicate`, `skipped_no_text`, `skipped_no_doi`); which paper was skipped and why is not kept | `agentic_kg.migration.live` (`AcquisitionResult`) |
| Duplicate arrivals | Detected before full-text fetch on every alias the record carries (DOI, arXiv, Semantic Scholar, OpenAlex), then **dropped** | `agentic_kg.migration.live.acquire_live_papers` |
| What was read | Not recorded. The segmenter knows which sections it found; the extractor keeps a four-section keep-list and a 120,000-character cap (SEG-6, SEG-7); the legacy path stores `extraction_incomplete`; page numbers are lost | `agentic_kg.extraction.section_segmenter`, `agentic_kg.migration.ingestion.documents` |
| Claims | No claim type. A Problem carries `metric`, `baseline`, `dataset`, `assumption`, `constraint` as attributes; ProblemConcept splits `verified_baselines` from `claimed_baselines` | ontology `ATTRIBUTES`; `agentic_kg.knowledge_graph.models.supporting` |
| Retrieval evaluation | R-3 specifies an **answer-level**, model-judged B0/B1/B2 comparison on a frozen question set. The question set exists as a draft: `questions.v1.yml` in the ground-truth-chain fixture set — 30 questions (27 answerable, 3 unanswerable) with verbatim gold quotes over the eight committed papers, validated by `check_questions.py`. No retrieval-only, model-free comparison exists; backlog D-3 and V-2 are "not measured" | R-3 spec; ground-truth-chain fixture set |

Two portfolio facts also bear on the decisions (project document
`papers-to-progress-alignment.md`): the planned empirical paper needs a gold set of claims in the
X/Y/Z/Δ/C shape with extends/contradicts edges, and the literature it reviews finds that graph
memory does not reliably beat BM25 or dense retrieval, and that model-proposed `contradicts` edges
have low recall and specificity.

## 2.1 Alignment with the adoption design (revision of 2026-12-07)

The owner supplied the parts of "agentic-kg: adoption design for the AI-aware model" (drafted
2026-12-03, not yet committed to this repository) that bear on the nine patterns. This note is
revised against them. The full document has still not been read; what follows is the owner's
summary, restated so later readers can check each decision against it.

**Deterministic skeleton** (the adaptive layer may not generate around these): the graph schema
(Paper, Problem, ProblemConcept, Mention, Topic and their edges); every graph write (the adaptive
layer proposes, the skeleton commits with provenance); provenance on every node and promotion;
the taxonomy structure (Domain, Area, Subtopic are not generated at runtime); the audit path
(every curation decision logged with inputs, reasoning trace and outcome).

**Three adaptive seams:** promotion review (Mention → Concept, Concept → Problem); taxonomy
placement; duplicate and alias detection (the agent proposes a merge, the merge is a deterministic
graph operation).

**Confidence tiers:** auto-commit, review-before-commit, reject. Thresholds are owner-approved and
change only through the governance workflow. **Capability grants** are per Subtopic.

**First slice:** one Subtopic, promotion review only, shadow mode against the current rule on a
labeled replay set. It changes nothing in the graph schema, the write path or the provenance
contract.

**Consequences applied in this revision.**

| Owner's ruling | Effect on this note |
|---|---|
| Items 2, 3, 4, 9 are schema changes and cannot ride in the first slice | All four are now **separate, later work**. §5.5–§5.9 and §6 state the schema migration each needs. The interim edge rule (4a) is also later: it needs no schema migration but it changes what the write path accepts |
| Item 6 conflicts with "taxonomy is not generated at runtime" | Recast as a **proposal to the owner**. Nothing proposes at run time inside the adaptive layer; a deterministic report over the audit log lists the evidence and the owner decides |
| Items 5 and 7 fold into the taxonomy-placement and duplicate-detection seams | Neither is a mechanism of its own any more. Item 5 is the placement seam's audit record plus a derived view of it. Item 7 is a case the duplicate-detection seam must handle |
| Item 1 must not duplicate the audit path | Checked (below). The curation half is already carried; only the pre-candidate half is missing. Item 1 shrinks to that gap and stores no second state |
| Item 8 touches no skeleton part | Unchanged; it runs alongside the first slice |

**Check requested by the owner: does the audit path already carry item 1?** Partly.

| Stage of a source's life | Already recorded | Where |
|---|---|---|
| Candidate submitted, validated, rejected | Yes, one ledger entry per candidate with status and failure kind | KGIS candidate ledger (`agentic_kg.migration.ingestion.stores`) |
| Admission policy outcome, adviser grade with the evidence text and prompt version | Yes | `ReviewItem` (`agentic_kg.knowledge_graph.models.review_item`), written by `agentic_kg.pipeline.curate` |
| Human decision | Yes, append-only, with decider, time, note, committed epoch and identities | `ReviewDecisionRecord` |
| Canonical commit | Yes, plan, operation and epoch | KGCS executor through `agentic_kg.migration.curation.commit` |
| Run totals | Yes | `PipelineRun` |
| Discovered, matched as a duplicate, no identifier, no usable text, segmented, extraction failed for a section | **No.** Counters only; the source and the reason are not kept | `agentic_kg.migration.live` (`AcquisitionResult`) |

So a "queue item with a state machine" would store, a second time, everything from submission
onward. The gap is the acquisition half, before a candidate exists.

**Two observations for the owner.**

- The adoption design's target home is a specs folder under the control plane. The governance
  delta currently declares no Spec directory ("not declared … this repo has no content for
  them"), and the layout check requires a slot that holds content to be declared. Committing the
  design there needs the slot declared in the delta in the same change.
- On the owner's open question, which Subtopic has the richest replay set: from the committed
  gold files, **Knowledge Graphs**. Human-labelled gold exists for four papers under it (13
  labelled problems), against two papers (8 problems) under Information Extraction, and both
  reconciled papers carry Knowledge Graphs. Caveat: these labels are entity and problem
  extraction labels. Labels for promotion decisions themselves are thinner: the 29 hand-labelled
  same/different concept pairs (`concept_calibration_pairs.yml`) are not tied to a Subtopic. A
  replay set for promotion review would be built from the gold problems' `involves_concepts`
  links plus those pairs. The second open question (whether taxonomy placement waits for a second
  slice) decides when items 5 and 6 can start; this note assumes it waits.

## 3. Decision table

Values: **have** (already present), **adopt** (take as is), **adapt** (take the idea, change the
mechanism), **later** (separate later work; schema or write-path change, migration stated),
**reject**. "Slice" says when it may run relative to the adoption design.

| # | Pattern | Decision | Reason | Component touched | Slice |
|---|---|---|---|---|---|
| 1 | Queue item with a state machine and a per-stage log | **Adapt, narrowed** | The audit path already carries every stage from candidate submission to commit. Only acquisition outcomes are missing. Add those as events on the existing audit path; a source's "state" is a derived read over audit plus ledger, never a second stored state. Subsumes backlog D-1b | `agentic_kg.migration.live`, `agentic_kg.migration.run`; audit records; Runs page | After the first slice (it adds event kinds to the audit path) |
| 2 | Read depth and evidence grade on the Paper node | **Later** | Adds attributes to Paper: a schema change. Still wanted: nothing records which version was read or how much reached the extractor | ontology `ATTRIBUTES`, structured paper arm, projector | Separate, with its own ADR |
| 3 | Claims layer between Mention and ProblemConcept | **Later** | Adds a node type and two relation types to a skeleton that lists five node types. Highest research value, so it gets its own ADR and a shadow phase, not a ride on a slice | ontology module, extractor, admission policy, projector | Separate, after item 8's result |
| 4 | Typed edges with the "concrete shared claim" acceptance test | **Later** (test adopted, edge names rejected) | EXTENDS and CONTRADICTS exist; `applies` exists; `measures` is a claim's metric; `same_idea` is a merge, which is the duplicate-detection seam's job. The acceptance test is adopted in principle, but enforcing it changes what the write path accepts | relation validator in `agentic_kg.migration.ingestion` | Separate; interim form needs no schema migration, claim form follows item 3 |
| 5 | Routing log for taxonomy decisions | **Have, once the placement seam opens** | The skeleton already requires every curation decision to be logged with inputs, reasoning and outcome. A routing log is that record for the placement seam, filtered. No new mechanism: one derived view | placement seam audit records; derived view in the Artifacts directory | With the placement seam (second slice, pending the owner) |
| 6 | Subtopic creation threshold (three bad fits) | **Adapt: proposal to the owner** | Runtime creation is ruled out by the skeleton. The count of three is kept only as the trigger for a deterministic report that puts the evidence in front of the owner; the taxonomy changes by pull request through governance | report over placement audit records; `seed_taxonomy.yml` by PR only | After the placement seam has produced audit records |
| 7 | Second-source path | **Fold into duplicate detection** | A repeat arrival is a duplicate proposal: "this record is the same source as that Paper". The seam proposes with a confidence signal; the merge, and the aliases and provenance it adds, are the deterministic operation. Exact identifier matches stay deterministic, as today | duplicate-detection seam; `agentic_kg.migration.live` | With the duplicate-detection seam |
| 8 | Retrieval baseline | **Adapt** | Touches no skeleton part. Reuse the existing 30-question set; retrieval-only and model-free | new module under `agentic_kg.evaluation`; report in the Artifacts directory | **Now, alongside the first slice** |
| 9 | Standing debates | **Later** | A read model over claims and CONTRADICTS edges; depends on items 3 and 4 and adds a projection and an endpoint | projection, API | After items 3 and 4 |

Rejected outright (recorded so they are not re-proposed): the Markdown index as system of record;
the cooperative lock; timeout-resolved gates; `same_idea`, `measures` and `applies` as new edge
types; any creation of taxonomy nodes at run time; a second gold question set; a stored
per-source state machine that repeats the audit path.

## 4. Cross-cutting decisions

- **D-0.2 Everything new is a proposal; the skeleton commits.** Nothing in this note adds a
  canonical write surface. Reason: ADR-0003 §1 and the adoption design's skeleton.
- **D-0.3 Path resolution.** New scripts read directory slots from the governance delta's
  *Repository Layout* section through one small resolver (proposed `agentic_kg.paths`), locate
  package data with `importlib.resources`, and take fixture locations as arguments supplied by the
  test suite's existing fixture locator. The governance delta's own location is fixed by the
  governance canon and is the single anchor. Reason: the owner's constraint. Interpretation to
  confirm at review: "the repo's deltas" is read as the governance delta.
- **D-0.4 Determinism.** Every test and the item 8 evaluation run from code with no model call, no
  network and no clock: replayed completions, a fixed clock, seeded bootstrap.
- **D-0.5 Thresholds are the owner's.** No item sets or changes a confidence threshold. Where a
  rule needs a number (item 6's count of three), the number is a proposal recorded here and takes
  effect only through the governance workflow. This replaces the first draft's routing-log
  thresholds (confidence 0.8, margin 0.15), which are withdrawn.
- **D-0.6 Schema changes need an ADR each.** Items 2, 3 and 4 amend ADR-0003; each ADR carries its
  migration. This note proposes; the ADR decides.
- **D-0.7 Closed vocabularies.** New event kinds and reasons are enums validated at write time.
- **D-0.8 Seam work follows the adoption design's slices.** An item that maps to a seam starts
  when that seam's slice starts and inherits its rules: shadow first, the three confidence tiers,
  per-Subtopic capability grants, audit of inputs, reasoning and outcome. This note adds no
  mechanism beside a seam.
- **D-0.9 Deterministic reports are skeleton code, not agents.** Item 6's report and item 8's
  evaluation read the audit log and committed fixtures across Subtopics. They make no proposal a
  grant would need to scope; they print evidence for a human.

## 5. Plan

Effort: S ≈ one worker task, M ≈ two to three, L ≈ a feature arc. Each item becomes one feature
spec in the Features directory and one row in the backlog.

**Track A — may start now (no skeleton part touched).**

| Order | Item | Value | Effort |
|---|---|---|---|
| A1 | 8 Retrieval baseline (§5.1) | Decides whether the later schema work is worth doing; closes D-3/V-2 in part | S |

**Track B — follows the adoption design's slices (no schema change).**

| Order | Item | Starts with | Effort |
|---|---|---|---|
| B1 | 1 Acquisition events on the audit path (§5.3) | After the first slice, with the owner's agreement to extend the audit path | S–M |
| B2 | 7 Second source as a duplicate-detection case (§5.4) | The duplicate-detection seam's slice | S |
| B3 | 5 Routing view over placement audit (§5.6) | The taxonomy-placement seam's slice | S |
| B4 | 6 Subtopic evidence report to the owner (§5.7) | After B3 has data | S |

**Track C — separate later work (schema or write-path change; one ADR each).**

| Order | Item | Schema migration needed | Effort |
|---|---|---|---|
| C1 | 4a Edge acceptance test, interim (§5.2) | None; a validation rule. Existing relations are re-checked and reported, not deleted | S |
| C2 | 2 Read depth and evidence grade (§5.5) | Three Paper attributes; ontology version bump; projector field; backfill from the committed corpus, `not_recorded` elsewhere | S–M |
| C3 | 3 Claims layer (§5.8) | New entity type `Claim`, two relation types, five attributes; ontology version bump; new projection label, constraint and index; no rewrite of existing nodes | L |
| C4 | 4b Edge acceptance test, claim form (§5.9) | `claim_refs` on relation candidates; existing EXTENDS / CONTRADICTS edges re-validated and flagged | M |
| C5 | 9 Standing debates (§6) | No stored schema; a projection read model and one endpoint | M |

Within Track C the order is by value against effort, and C3 onward waits on item 8's result
(D-8.7).

### 5.1 Item 8 — Retrieval baseline (Track A1, alongside the first slice)

**Question answered.** For a research question, does retrieval that uses the graph return the
passages that answer it more often than plain full-text search over the same papers?

**Gold-question set.** Reuse `questions.v1.yml` from the ground-truth-chain fixture set.

- 30 questions over the eight committed papers: about 12 single-fact, 6 multi-fact, 6 cross-paper,
  3 comparison, 3 unanswerable. Each answerable question has one or more gold items
  `(paper slug, verbatim quote)`; `check_questions.py` already asserts every quote is a substring
  of its paper text.
- **D-8.1** No new set is written. Reason: a second set would split owner review effort and make
  R-3 and this evaluation incomparable. The source's 20–25 is met by the 27 answerable questions.
- **D-8.2** The set is still `status: draft`, pending owner approval under R-3 AC-11. The evaluation
  runs on it now and stamps the file's SHA-256 and status into the report; numbers are labelled
  provisional until the set is approved and frozen. Reason: the measurement should not wait on an
  approval that changes wording, not gold spans.
- **D-8.3** The three unanswerable questions are excluded from ranking metrics and reported
  separately as "top score" per arm (no gold passage exists to rank). Reason: they test abstention,
  which is an answer-level property R-3 measures.
- Addition to the fixture set: none to the questions. One derived file, the **gold passage map**
  (question id → paper slug → character span of each quote in the paper text), is computed by the
  script on every run, not committed.

**Retrieval unit.** A passage: one section chunk as produced by `SectionChunker`
(`agentic_kg.migration.ingestion.documents`), addressed by the fragment grammar
`sec:<slug>#chars:<start>-<end>`. A passage is **relevant** to a question when its span overlaps a
gold quote span by at least half the quote's length. Paper-level relevance (the right paper
appears) is reported as a second, easier view.

**Arms.** All built from the same eight paper texts, with no model and no network.

| Arm | What it retrieves with |
|---|---|
| A. Full text | BM25 (Okapi, k1 = 1.5, b = 0.75, fixed tokenizer: NFKC, casefold, split on non-alphanumerics) over passage text. Implemented in the module; no new dependency |
| B. Graph | The deterministic "new" arm of the migration evaluation (`build_new_arm`: replayed completions → candidates + evidence). Score a passage by BM25 of the question against the *texts of the candidates evidenced in that passage* (entity surface forms, problem statements, attribute values), plus one hop: a candidate reached by a relation from a matched candidate contributes its evidence passages at a fixed discount (0.5) |
| C. Fused | Reciprocal rank fusion of A and B (k = 60) |

- **D-8.4** No dense retriever in the committed comparison. Reason: an embedding call is a network
  call, which breaks determinism. A dense arm is allowed later only from committed, recorded
  vectors, and is then reported as a fourth arm, never mixed into A.
- **D-8.5** Arm B is graded on the ledger-level candidates, not the canonical graph. Reason: almost
  nothing auto-applies today, so a canonical-only arm would measure the admission policy, not
  retrieval. The report states this in its header.

**Metrics.** Per arm, over answerable questions: Recall@5, Recall@10, MRR, nDCG@10, at passage
level and paper level; the same split by question kind; paired difference C − A and B − A with a
bootstrap interval resampled over questions (seeded; the unit is the question). Honest-null
policy as in `agentic_kg.evaluation.metrics`: a metric with no denominator is `None` with a reason.

**Scoring script.** Proposed module `agentic_kg.evaluation.retrieval_baseline`, runnable as
`python -m agentic_kg.evaluation.retrieval_baseline`.

- Arguments: `--questions`, `--corpus` (the paper texts), `--k` (default 10), `--seed`
  (default 0), `--out-json`, `--out-md`. No argument has a literal default path; the test suite and
  the workflow pass them from the fixture locator and from the resolver in D-0.3.
- Steps: load and validate the questions (reuse the checks in `check_questions.py`); build passages;
  compute the gold passage map; build arms A, B, C; rank; score; write the JSON report and a
  Markdown rendering.
- Output: the Markdown report is a derived view in the Artifacts directory (evaluation section),
  file name `retrieval-baseline-<questions sha, 8 chars>.md`, whose first lines name this note and
  the feature spec as the documents it projects, plus commit, question-set SHA and status, arm
  definitions and seed. The JSON is a build artifact, not committed.
- Exit code: 0 when the report is written; non-zero only on invalid input. It never fails on a
  result. **D-8.6** No pass threshold. Reason: the purpose is to learn the size of the gain;
  a target number would invite tuning to the eight papers.

**Tests** (deterministic, pytest, no model).

1. Two runs on the same commit produce byte-identical JSON.
2. A three-passage toy corpus with hand-computed BM25 ranks and metrics matches exactly.
3. Every gold quote maps to at least one passage (fails loudly if chunking loses a quote).
4. A question whose gold passage is ranked first yields MRR 1.0, and one whose gold passage is
   absent yields 0 and is counted, not dropped.
5. Arm B with an empty candidate set returns an honest null, not zeros.
6. Fusion is order-independent (A,B) vs (B,A).

**Decision rule recorded now (D-8.7).** If the fused arm's nDCG@10 gain over full text is not
distinguishable from zero (interval includes 0) on the approved set, item 3 proceeds only as far as
its shadow phase and items 4b and 9 stay parked until a larger corpus is measured. The evaluation
reads committed fixtures only, touches no skeleton part and involves no agent, so it needs no
capability grant. Reason: build
the expensive layers on a measured benefit, as the source's own experience recommends.

### 5.2 Item 4a — Edge acceptance test, interim form (Track C1, later)

- **Why later.** It adds no schema, but it changes what the write path accepts, which the first
  slice must not do.
- **Rule.** A relation candidate of type EXTENDS, CONTRADICTS, DEPENDS_ON or REFRAMES is valid only
  if it carries at least one evidence row whose quoted text is located in the source paper and
  whose span, or the two endpoint spans together, state the relation. A relation whose only support
  is embedding similarity, a shared topic or a shared concept is rejected with reason
  `no_shared_statement`.
- **Schema.** No new relation type. One new rejection reason in the candidate validator.
- **Service.** A `RelationEvidenceRule` beside the ontology validator; the legacy extractor's
  similarity path (`_extract_by_similarity`, RELATED_TO) is not wired into the canonical path and a
  regression test keeps it that way. The legacy enum drift (SUPERSEDES, SPECIALIZES, GENERALIZES
  exist only in the extractor) is recorded, not fixed here. **D-4.1** Those three stay out of the
  canonical vocabulary until a measured need. Reason: every added relation type is a new review
  surface with no gold labels.
- **Migration.** No schema migration. Existing relations are re-checked by a report; none is
  deleted. Rejected candidates are counted in the run report's deferral reasons.
- **Tests.** Relation with a quoted span naming both endpoints → accepted; similarity-only →
  rejected with the named reason; evidence quote not found in the paper text → rejected; the count
  appears in the run report.

### 5.3 Item 1 — Acquisition events on the audit path (Track B1)

- **What is not built.** No `SourceItem` node, no stored state, no state machine. The first
  draft's design is withdrawn because it repeated the audit path from submission onward (§2.1).
- **What is added.** Event kinds on the existing audit path for the stages before a candidate
  exists, one record per source per run: `discovered`, `duplicate_exact` (matched an existing
  identifier), `no_identity`, `no_text`, `text_acquired`, `segmented`, `extraction_failed`. Each
  carries the skeleton's audit fields: inputs (source API, query id, identifiers seen), reasoning
  (the rule that fired; these stages are deterministic, so the trace is the rule name and its
  values) and outcome.
- **State is derived.** "Where is this source?" is answered by a read over these events, the
  ledger entries and the review records, keyed by the Paper semantic key. Resumption needs no
  queue: a source whose last event is not terminal is picked up by the next run, inside the
  existing budgets. **D-1.1** One record of truth per stage; nothing is stored twice.
  **D-1.2** No lock file and no timeouts; the writer lease already enforces a single writer.
- **Service.** `acquire_live_papers` and `execute_migration` emit the events; a read endpoint
  `GET /api/sources/{key}/history` assembles the derived view; the run page links to it.
- **Migration.** None to the graph schema. The audit path gains event kinds, which is why this
  waits for the owner's agreement after the first slice. No history is invented for past runs.
- **Tests.** The four counters in `AcquisitionResult` equal the number of events of the matching
  kind; a run interrupted after each stage and re-run yields the same candidate ids and no
  duplicate events; the derived history for a committed paper lists acquisition, ledger, review and
  commit records in order with no stage reported twice.

### 5.4 Item 7 — Second source, as a duplicate-detection case (Track B2)

- **Not a mechanism of its own.** It is one of the cases the duplicate and alias detection seam
  must cover, and it is specified here so that slice includes it.
- **Deterministic part (today's behaviour, kept).** A record whose DOI, arXiv id, Semantic Scholar
  id or OpenAlex id equals an existing Paper's alias is the same source. No agent is asked.
- **Seam part.** A record with no shared identifier that may be the same work (a preprint and its
  published version, a record missing its DOI) is a duplicate *proposal* with a confidence signal,
  routed by the three tiers. The agent sees only the Subtopic it is granted.
- **What the merge does (skeleton).** The merge operation, deterministic and audited, adds the new
  identifiers as aliases and records the arrival as provenance on the Paper: which source and query
  delivered it, and when. Today the exact-match case drops this; after this item it is recorded by
  the same operation, with a deterministic evidence id so a replay adds nothing.
- **Re-read.** Whether a second arrival should trigger a new read depends on knowing what was read
  the first time, which is item 2. Until item 2 exists, a second arrival never triggers a re-read.
- **D-7.1** Repository path and canonical URL are not added as identities. Reason: code
  repositories are not a source type yet (see the resource-entity plan).
- **Schema migration.** None: aliases and evidence already exist. The provenance contract is used,
  not changed.
- **Tests.** Same paper via two APIs → one Paper, two provenance records, same ids on replay;
  preprint then published record without a shared id → one proposal in the review tier, no merge
  until decided; identical repeat → nothing new; `skipped_duplicate` equals the number of
  `duplicate_exact` events (item 1).

### 5.5 Item 2 — Read depth and evidence grade (Track C2, later)

- **Why later.** It adds attributes to Paper, a schema change outside the first slice.
- **Read record** (an audit event, item 1's path): `source_kind` (published, preprint, open-access
  copy), `version` (arXiv version or publisher DOI), `text_sha256`, `char_count`, and per section:
  `found`, `kept` (reached the extractor), `truncated`.
- **Paper attributes** (three, asserted by the structured arm because they are a deterministic
  read): `read_depth` ∈ {`full`, `partial`, `abstract_only`, `metadata_only`}, `read_version`,
  `evidence_grade` ∈ {A, B, C, D}.
- **Grade function (pure, in code).** A: primary full text, every wanted section kept, nothing
  truncated. B: primary full text with a wanted section missing or truncated. C: abstract only.
  D: metadata only or a stub. **D-2.1** The grade describes the read, not the paper's quality.
- **Schema migration.** Three terms added to the ontology's attribute set and the ontology version
  bumped; one projector mapping; no existing node rewritten. Backfill: papers in the committed
  corpus are re-read and get real values; every other existing Paper gets no `read_depth` and
  grade D with reason `not_recorded`. No value is inferred. Reversible by dropping the three
  attributes.
- **Tests.** The grade function over a table of cases; the eight corpus papers produce the depth
  the segmentation measurements already document; a re-read with more sections supersedes the
  earlier assertion rather than duplicating it.

### 5.6 Item 5 — Routing view over the placement seam's audit (Track B3)

- **Not a mechanism of its own.** When the taxonomy-placement seam is opened, the skeleton already
  requires each placement decision to be logged with inputs, reasoning trace and outcome. That
  record *is* the routing log.
- **What this item asks of that slice.** The placement audit record must carry: the chosen path
  (Domain / Area / Subtopic), the alternatives the agent considered with their confidence signals,
  the tier the decision fell in, the taxonomy hash, and, for a human decision, who decided.
  Nothing else is added.
- **Derived view.** A generated page in the Artifacts directory (reference section) listing, per
  Area, the decisions a later run might make differently: those in the review-before-commit tier
  and every human override. It names this note and the seam's feature spec as its sources. The
  filter uses the owner-approved tiers, so it introduces no threshold of its own (D-0.5).
- **Schema migration.** None.
- **Tests.** A replayed run yields the same view twice; a human override appears with its decider;
  a taxonomy change alters the hash on new records only.

### 5.7 Item 6 — Subtopic evidence report to the owner (Track B4)

- **Recast.** The source creates a subtopic when three entries would be forced into a bad fit.
  Here nothing creates or proposes taxonomy at run time. **D-6.1** The pattern survives only as a
  deterministic report that tells the owner where the tree is under strain.
- **Rule (pure, in code, over the placement audit records).** When three or more distinct papers
  under one Area were placed at Area level for lack of a fitting Subtopic, or were placed in a
  Subtopic only in the review-before-commit tier, and they share at least one resolved concept,
  the report lists that Area, the papers and the shared concepts. The count of three is the
  source's number, recorded as a proposal under D-0.5.
- **What happens next.** The owner reads the report (run page and the weekly roll-up). If the
  owner decides a Subtopic is warranted, the change is a pull request to `seed_taxonomy.yml`
  through the governance workflow; the taxonomy hash changes and only the listed papers are
  re-placed. **D-6.2** The owner names the Subtopic; the system lists evidence only.
- **Schema migration.** None.
- **Tests.** Two papers → not listed; three with a shared concept → listed once; three with none →
  not listed; a fourth paper joins the existing entry.

### 5.8 Item 3 — Claims layer (Track C3, later)

- **Why later.** The skeleton names five node types. A `Claim` is a sixth, with new edges; that is
  a schema decision for the owner, taken in its own ADR, not something a slice may introduce.
- **Shape.** Entity type `Claim`. Attributes: `claim_type` (closed: `result`, `comparison`,
  `limitation`, `method_property`, `definition`), `text`, `metric`, `value` (string as printed),
  `value_number` and `unit` when parseable, `conditions` (dataset, setting, baseline — repeated
  attribute), `quoted_text`, `section`. Relations: Claim `EXTRACTED_FROM` Paper (existing type);
  Claim `ABOUT` ResearchConcept / Model / Method; Claim `ADDRESSES` Problem.
- **Mapping to the benchmark shape.** X (subject) = `ABOUT` targets; Y (property) = `metric`;
  Z (conditions) = `conditions`; Δ (effect) = `value` with `claim_type`; C (context) = section and
  evidence. Reason for this shape over the source's flat line: it is the shape the planned gold
  set uses, so the extractor can be graded by the existing harness.
- **Identity.** `(doi, section, sha(NORM(text)))`, the Problem rule. No similarity. Two papers
  stating the same thing are two claims; equivalence is a duplicate-detection proposal.
- **Number check (deterministic).** A claim with a `value` is valid only if that value appears in
  its `quoted_text` after `NORM`. Failure rejects the candidate with reason `value_not_in_quote`.
- **Where it sits.** A Mention remains a Mention. A Claim is a sibling extracted from the same
  passage; `ADDRESSES` ties it to the Problem. Promotion review (the first seam) is unchanged.
- **Phasing.** *Shadow:* extractor and number check write to the candidate ledger only; measure
  precision, recall and number-check failure rate on a gold slice. *Admission:* decided in the
  ADR, with the queue-volume measurement in hand. **D-3.1** No canonical admission before that
  ADR. **D-3.2** The gold slice starts with the two reconciled papers.
- **Schema migration.** One entity type, two relation types and five attributes added to the
  ontology, version bumped. In the projection: a new label with a uniqueness constraint on its key
  and a vector index, added by the schema manager with a schema-version bump. No existing node or
  edge is rewritten. Existing Problem `metric` / `baseline` attributes stay; they are marked
  superseded only where a claim with the same quote exists. Reversible while in shadow by removing
  the type from the ontology; after admission, by a compensating KGCS plan.
- **Tests.** Replay-client extraction is byte-stable; number check table; identity stable across
  whitespace and hyphenation variants; ontology test still asserts all term sets are non-empty;
  shadow isolation test still passes.

### 5.9 Item 4b — Edge acceptance test, claim form (Track C4, later)

Once claims exist: an EXTENDS or CONTRADICTS relation must reference at least one claim on each
endpoint (`claim_refs`), and for CONTRADICTS the two claims must share `metric` or an `ABOUT`
target. A relation naming only a shared topic or concept is rejected. This is the source's
acceptance test stated in this ontology's terms. All CONTRADICTS candidates fall in the
review-before-commit tier by default (reason: measured low recall and specificity of
model-proposed contradictions; the tier assignment itself is the owner's to approve).

**Schema migration.** `claim_refs` added to relation candidates of those types. Existing EXTENDS
and CONTRADICTS edges are re-validated by a report and flagged where they have no claim on either
end; none is deleted without a human decision.

## 6. Item 9 — Standing debates (Track C5, later)

- **Entry condition.** Items 3 and 4b admitted, and at least one human-approved CONTRADICTS pair
  between claims that address the same Problem.
- **Sketch.** Not a node type. A read model in the projection: for a Problem, the claims that
  address it, split into sides by two-colouring the contradiction graph among them; if the graph
  is not two-colourable the debate is shown as multi-sided, not forced into two. Each side lists
  its claims with conditions, so a reader can see whether the disagreement is about data, setting
  or method. `GET /api/problems/{id}/debate`; one panel on the problem page.
- **Schema migration.** No stored schema of its own; it reads what items 3 and 4b store. One
  projection query and one endpoint.
- **Why not now.** Without claims the sides would be whole papers; without the acceptance test the
  contradictions would be similarity guesses.

## 7. Decision log

| Id | Decision | Reason |
|---|---|---|
| D-0.1 | Closed 2026-12-07: the adoption design's relevant parts were supplied by the owner and this note was revised against them (§2.1). Where the full document, once committed, differs from the summary, the document wins | It has still not been read in full |
| D-0.2 | Everything new is a proposal; the skeleton commits | ADR-0003 §1; adoption design |
| D-0.3 | Paths resolve from the governance delta, package resources or passed arguments | Owner constraint |
| D-0.4 | Tests and the evaluation are model-free, network-free, clock-free | Owner constraint |
| D-0.5 | No item sets a confidence threshold; numbers here are proposals | Thresholds are owner-approved through governance |
| D-0.6 | One ADR per schema change, each with its migration | Skeleton change |
| D-0.7 | New event kinds and reasons are closed enums | Fail at write time |
| D-0.8 | Seam work follows the adoption design's slices and rules | No mechanism beside a seam |
| D-0.9 | Deterministic reports are skeleton code, not agents | No capability grant to scope |
| D-1.1 | Item 1 adds acquisition events to the audit path; state is derived | The audit path already carries the rest |
| D-1.2 | No lock file, no timeout gates | Writer lease exists |
| D-2.1 | Evidence grade measures the read, not paper quality | Deterministic, not an opinion |
| D-3.1 | Claims are shadow-only until their ADR | Schema decision and queue volume |
| D-3.2 | Claim gold slice starts with the two reconciled papers | Reuse reviewers and labels |
| D-4.1 | No new relation types; `same_idea` is a merge, `measures` is a claim, `applies` exists | ADR-0003 §2 |
| D-5.1 | Withdrawn. Item 5 is the placement seam's audit record plus one derived view | Owner ruling; no thresholds of its own |
| D-6.1 | Item 6 is a report to the owner; nothing is created or proposed at run time | Taxonomy is skeleton |
| D-6.2 | The owner names any new Subtopic | Same |
| D-7.1 | Identity stays DOI / arXiv / Semantic Scholar / OpenAlex | Repositories are not a source type yet |
| D-7.2 | Item 7 is a case of the duplicate-detection seam; exact identifier matches stay deterministic | Owner ruling |
| D-8.1 | Reuse the 30-question set | One set, one owner review, comparable with R-3 |
| D-8.2 | Run on the draft set, stamp SHA and status, label provisional | Do not block measurement on approval |
| D-8.3 | Unanswerable questions excluded from ranking metrics | They test abstention |
| D-8.4 | No dense arm unless from committed vectors | Determinism |
| D-8.5 | Graph arm graded on ledger candidates | Canonical graph is near-empty by policy today |
| D-8.6 | No pass threshold | Avoid tuning to eight papers |
| D-8.7 | Track C3 onward waits on a measured gain | Spend on evidence |

## 8. Open points for the owner's review

1. Confirm D-0.3's reading of "the repo's deltas".
2. Commit the adoption design (and declare the Spec directory slot in the governance delta in the
   same change) so this note can cite it instead of a summary.
3. Approve or amend `questions.v1.yml` (R-3 AC-11) so item 8's numbers stop being provisional.
4. The adoption design's two open questions. This note's input: Knowledge Graphs has the richest
   labelled set (§2.1), and items 5 and 6 are planned on the assumption that taxonomy placement
   waits for a second slice.
5. Agree that item 1's acquisition events may extend the audit path after the first slice.
6. Item 3's `claim_type` list and the two relation names (`ABOUT`, `ADDRESSES`) are proposals for
   its ADR, not settled vocabulary.
