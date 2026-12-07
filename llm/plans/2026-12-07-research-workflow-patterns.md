# agentic-kg — Patterns from an external research-desk workflow: decisions and plan

Date: 2026-12-07
Status: Proposed (design only; no implementation in this change)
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

**Inputs that could not be read.** Both are named in the request and neither is in this
repository nor in the project documents reachable from the session that wrote this note:

- the owner's review `research-workflow-review.md` (Agentic SE project documents);
- the pilot document `agentic-kg-adaptive-seam-pilot.md`.

The nine candidate patterns were taken from the request text, which repeats them. **D-0.1:** if the
pilot document constrains the seam differently from ADR-0003/ADR-0004 as read below, the pilot
wins and the affected item is re-decided at review. Reason: this note must not silently override a
document it has not seen.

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

## 3. Decision table

Values: **have** (already present), **adopt** (take as is), **adapt** (take the idea, change the
mechanism), **defer** (not now; entry condition stated), **reject**.

| # | Pattern | Decision | Reason | Component touched |
|---|---|---|---|---|
| 1 | Queue item with a state machine and a per-stage log | **Adapt** | The run-level and candidate-level records exist; the per-source record between them does not, so a skipped or half-processed paper leaves only a counter. Adapt, not adopt: the record is a typed store with compare-and-set, not a JSON file per item moved between folders, and its states are driven by code, not by a model reading a contract. Subsumes backlog D-1b | `agentic_kg.migration.live`, `agentic_kg.migration.run`, `agentic_kg.pipeline.nightly`, `agentic_kg.pipeline.curate`; new model and store beside `pipeline_run`; Runs page |
| 2 | Read depth and evidence grade on the Paper node | **Adapt** | Nothing records which version was read or how much of it reached the extractor, and SEG-7 shows that "the paper was ingested" can mean four sections of it. Adapt: the read is an event, so its detail belongs to the source item (item 1); the Paper carries only three derived, deterministic attributes | source-item store; structured paper arm `agentic_kg.migration.ingestion.papers`; ontology `ATTRIBUTES`; projector |
| 3 | Claims layer between Mention and ProblemConcept | **Adapt** (shadow first) | Highest research value: it is the unit the planned benchmark grades and the unit items 4 and 9 need. Adapt: a `Claim` is a candidate type with evidence and a reproducible key, not a pipe-delimited line; and it is admitted to the canonical graph only after a shadow measurement, because model-extracted candidates route to review today and claims would multiply the queue | ontology module; new extractor in `agentic_kg.migration.ingestion.extractors`; admission policy `agentic_kg.migration.curation.policy`; projector; needs an ADR |
| 4 | Typed edges with the "concrete shared claim" acceptance test | **Adapt** | **Adopt the acceptance test; reject the new edge names.** EXTENDS and CONTRADICTS already exist. `applies` is already `APPLIES_METHOD` / `USES_MODEL`. `measures` is what a claim's metric and value express (item 3). `same_idea` is identity, which ADR-0003 makes a KGCS merge, never an edge. The test itself is missing: the legacy extractor can emit a relation from similarity alone | relation candidate builder and a validator in `agentic_kg.migration.ingestion`; `agentic_kg.extraction.relation_extractor` |
| 5 | Routing log for taxonomy decisions | **Adopt** | Cheap, and it is the same principle as `normalization_audit` ("rejections and failures are recorded, never silent") applied to the one decision surface that has no audit. Adopted with one change of medium: records in the run store, not lines in a Markdown file | `agentic_kg.extraction.topic_extractor`, topic candidate builder, new decision record; derived view in the Artifacts directory |
| 6 | Subtopic creation threshold (three bad fits) | **Adapt** | The threshold is a good trigger; automatic creation is not acceptable here. The taxonomy is a closed set hashed into `taxonomy_hash`, and a silent new subtopic would invalidate every skip check. Adapt: three bad fits raise a *proposal* for a human; the taxonomy file changes only by pull request | decision record from item 5; review queue (`agentic_kg.knowledge_graph.review_items`); `seed_taxonomy.yml` by PR only |
| 7 | Second-source path | **Adapt** | Half present: identity matching on every alias exists, but the repeat arrival is thrown away. Adapt to the evidence model: the arrival becomes an evidence row and aliases on the existing Paper, and a new read is triggered by a deterministic rule over the read record (item 2) | `agentic_kg.migration.live`, `agentic_kg.migration.ingestion.papers`, source-item store |
| 8 | Retrieval baseline, 20–25 gold questions, KG vs full-text search | **Adapt** | Needed before items 3, 4 and 9 are funded: the source itself reports only a modest gain, and the literature agrees. Adapt: reuse the existing 30-question set instead of writing a second one, and make the comparison retrieval-only and model-free so it is deterministic and can run in CI | new module under `agentic_kg.evaluation`; ground-truth-chain fixture set; report in the Artifacts directory |
| 9 | Standing debates | **Defer** | A debate is a read model over claims and CONTRADICTS edges; without items 3 and 4 it would be built on similarity-proposed contradictions, the least reliable relation the pipeline produces. Entry condition and sketch in §6 | projection and API, later |

Rejected outright (recorded so they are not re-proposed): the Markdown index as system of record;
the cooperative lock; timeout-resolved gates; `same_idea`, `measures` and `applies` as new edge
types; automatic subtopic creation; a second gold question set.

## 4. Cross-cutting decisions

- **D-0.2 Everything new enters as a candidate.** Claims, read attributes, channel evidence and
  relation changes are submitted through `CandidateSink` and reach the canonical graph only through
  KGCS. Reason: ADR-0003 §1; no item here may add a canonical write surface.
- **D-0.3 Path resolution.** New scripts read directory slots from the governance delta's
  *Repository Layout* section through one small resolver (proposed `agentic_kg.paths`), locate
  package data with `importlib.resources`, and take fixture locations as arguments supplied by the
  test suite's existing fixture locator. The governance delta's own location is fixed by the
  governance canon and is the single anchor. Reason: the owner's constraint, and the delta already
  says it is the only place a path may be declared. Interpretation to confirm at review: "the
  repo's deltas" is read as the governance delta.
- **D-0.4 Determinism.** Every test and the item 8 evaluation run from code with no model call, no
  network and no clock: replayed completions, a fixed clock, seeded bootstrap. Reason: the owner's
  constraint and the existing evaluation runner's rule.
- **D-0.5 No threshold lowering.** No item changes the admission gates (0.95 / 0.90). Reason: prior
  owner decision recorded in the completion plan.
- **D-0.6 Ontology changes need an ADR.** Items 2 and 3 add terms; item 3 adds an entity type. The
  implementation step opens one ADR amending ADR-0003 (next free number) before any code. This note
  proposes; the ADR decides.
- **D-0.7 State vocabulary is closed.** Item 1's states and item 5's reasons are enums validated at
  load. Reason: a typo must fail at write time, not appear as a new state in a report.

## 5. Plan, ordered by value against effort

Effort: S ≈ one worker task, M ≈ two to three, L ≈ a feature arc. Each item becomes one feature
spec in the Features directory and one row in the backlog.

| Order | Item | Value | Effort | Depends on |
|---|---|---|---|---|
| 1 | 8 Retrieval baseline | Decides whether 3, 4, 9 are worth building; closes D-3/V-2 in part | S | — |
| 2 | 4a Edge acceptance test (interim form) | Stops evidence-free relations reaching the ledger | S | — |
| 3 | 1 Source item and stage log | Auditability and resumption for every later item | M | — |
| 4 | 7 Second-source path | Stops discarding arrivals; cheap once item 1 exists | S | 1 |
| 5 | 2 Read depth and evidence grade | Makes "ingested" honest; feeds item 7's re-read rule | S–M | 1 |
| 6 | 5 Routing log | Audit for the last unaudited decision surface | S | — |
| 7 | 6 Subtopic proposal threshold | Taxonomy grows by evidence, under review | S | 5 |
| 8 | 3 Claims layer (shadow, then ADR for admission) | Research unit for the benchmark, edges and debates | L | 8 (go/no-go), 2 |
| 9 | 4b Edge acceptance test (claim form) | Final form of the test | M | 3 |
| — | 9 Standing debates | Deferred | — | 3, 4b |

### 5.1 Item 8 — Retrieval baseline (do first)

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
its shadow phase and items 4b and 9 stay parked until a larger corpus is measured. Reason: build
the expensive layers on a measured benefit, as the source's own experience recommends.

### 5.2 Item 4a — Edge acceptance test, interim form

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
- **Migration.** None; rejected candidates are counted in the run report's deferral reasons.
- **Tests.** Relation with a quoted span naming both endpoints → accepted; similarity-only →
  rejected with the named reason; evidence quote not found in the paper text → rejected; the count
  appears in the run report.

### 5.3 Item 1 — Source item and stage log

- **Schema.** `SourceItem` (model beside `PipelineRun`): `source_key` (the Paper semantic key),
  `namespace`, `aliases`, `state`, `revision`, `first_seen_run`, `last_run`, `channels` (item 7),
  `read` (item 2), `terminal_reason`. `SourceStageEvent`, append-only: `stage`, `outcome`, `at`,
  `run_id`, `detail` (bounded text), `counts`.
- **States** (closed enum): `discovered` → `identified` → `text_acquired` → `segmented` →
  `extracted` → `submitted` → `curated` → `projected`; side exits `second_source`, `no_identity`,
  `no_text`, `failed(stage)`. Transitions are a table in code; an illegal transition raises.
- **Store.** Same pattern as the run metadata store: one node per item in the application
  namespace, events as child nodes, writes compare-and-set on `revision`. **D-1.1** It is not a
  candidate and never enters the canonical graph. Reason: it is process state about a source, not a
  fact about the world. **D-1.2** No lock file and no timeouts. Reason: single-writer is already
  enforced by the writer lease; an item left mid-stream is simply resumable.
- **Service.** `acquire_live_papers` and `execute_migration` emit events at each stage boundary;
  the nightly planner resumes non-terminal items before starting new discovery, inside the existing
  budgets; the adviser stage records `curated`. Read API `GET /api/sources` and
  `GET /api/sources/{key}`; the run page links to its items.
- **Migration.** Forward only. Existing papers get one synthetic item in state `projected` with a
  single event `backfilled`; no history is invented.
- **Tests.** Transition table (every legal and illegal pair); resume after a simulated crash at
  each stage reaches the same terminal state and the same candidate ids as an uninterrupted run;
  two writers on one item → one wins, the other re-reads; the four former skip counters equal the
  number of items in the corresponding exit states.

### 5.4 Item 7 — Second-source path

- **Rule.** An arrival whose aliases match an existing item does not create a paper. It appends a
  *channel* to the item (`source api`, `query id`, `retrieved_at`, `locator`, `external ids`) and
  submits (a) one evidence row for the existing Paper, with a deterministic evidence id, and (b) any
  alias the Paper did not yet have, as alias candidates.
- **Re-read rule (deterministic).** A new read is scheduled only when the arrival points at a
  primary full-text source the read record does not already cover: a published version when only a
  preprint was read, a newer preprint version, or any full text when the item ended `no_text`.
  Otherwise the item's state does not change.
- **D-7.1** Identity is the existing alias match (DOI, arXiv id, Semantic Scholar id, OpenAlex id).
  Repository path and canonical URL from the source's list are not added. Reason: the corpus is
  papers; code repositories are not a source type yet (see the resource-entity plan).
- **Schema.** `channels` on the source item; no ontology change (evidence and aliases already
  exist).
- **Migration.** None. Past discarded arrivals cannot be recovered and are not guessed.
- **Tests.** Same paper via two APIs → one Paper, two channels, two evidence rows, same evidence
  ids on replay; arXiv-only then DOI arrival → alias added, re-read scheduled once; identical
  repeat → no new evidence row (idempotent); `skipped_duplicate` in the run report equals the
  number of second-source events.

### 5.5 Item 2 — Read depth and evidence grade

- **Read record** (on the source item): `source_kind` (published, preprint, open-access copy),
  `version` (arXiv version or publisher DOI), `text_sha256`, `char_count`, and per section:
  `found`, `kept` (reached the extractor), `truncated`.
- **Paper attributes** (three, asserted by the structured arm with confidence 1.0 because they are
  a deterministic read): `read_depth` ∈ {`full`, `partial`, `abstract_only`, `metadata_only`},
  `read_version`, `evidence_grade` ∈ {A, B, C, D}.
- **Grade function (pure, in code).** A: primary full text, every wanted section kept, nothing
  truncated. B: primary full text with a wanted section missing or truncated. C: abstract only.
  D: metadata only or a stub. **D-2.1** The grade describes the read, not the paper's quality.
  Reason: a quality judgement would be a model opinion; this is a measurement.
- **Service.** Structured paper arm emits the three attributes; ontology `ATTRIBUTES` gains three
  terms and `ONTOLOGY_VERSION` is bumped; the projector exposes them; ranking and the review page
  may show them. Covered by the ADR in D-0.6.
- **Migration.** Existing papers are re-read from the committed corpus where possible; all others
  get `read_depth` unset and grade D with reason `not_recorded`. No value is inferred.
- **Tests.** The grade function over a table of cases; the eight corpus papers produce the depth
  the segmentation measurements already document; a re-read with more sections raises the grade and
  supersedes the earlier assertion rather than duplicating it.

### 5.6 Item 5 — Routing log

- **Record.** `TaxonomyDecision`: paper key, chosen path (domain / area / subtopic), level
  reached, confidence, up to three alternatives with confidences, `reason` (closed enum:
  `clear`, `narrow_margin`, `fallback_to_area`, `below_confidence`, `human_override`),
  `taxonomy_hash`, run id, decided by.
- **What is logged.** **D-5.1** Only decisions a later run might make differently: every reason
  except `clear`. A decision is `clear` when confidence ≥ 0.8 and the margin to the runner-up is
  ≥ 0.15; both numbers are configuration, recorded in each record. Reason: the source's rule, and a
  log of every assignment is the assignment table, not a log.
- **Service.** The topic extractor returns the alternatives it already scores; the topic candidate
  builder writes the record to the run store. Human overrides are written by the review action.
- **Derived view.** A generated page in the Artifacts directory (reference section) listing
  decisions by area, naming this note and the feature spec as its sources.
- **Migration.** None; the log starts at deployment.
- **Tests.** Margin and confidence boundaries; a replayed corpus run yields the same records twice;
  a taxonomy change alters `taxonomy_hash` on new records only.

### 5.7 Item 6 — Subtopic proposal threshold

- **Rule (pure, in code).** When three or more distinct papers under one area have decisions with
  reason `fallback_to_area` or `below_confidence`, and share at least one resolved ResearchConcept,
  raise one `TaxonomyProposal` for that area listing the papers and the shared concepts.
- **D-6.1** The proposal goes to the review queue; approval produces a pull request against
  `seed_taxonomy.yml`. Nothing writes the taxonomy at run time. Reason: `taxonomy_hash` stability
  (project principle 6). **D-6.2** The human names the subtopic; the system only lists the shared
  concepts. Reason: no model call in a decision the hash depends on.
- **After approval.** The taxonomy hash changes; only the papers named in the proposal are
  re-routed, by the existing skip-check logic.
- **Tests.** Two bad fits → no proposal; three with a shared concept → one; three with none → none;
  a fourth paper joins the open proposal instead of opening a second.

### 5.8 Item 3 — Claims layer

- **Shape.** Entity type `Claim`. Attributes: `claim_type` (closed: `result`, `comparison`,
  `limitation`, `method_property`, `definition`), `text`, `metric`, `value` (string as printed),
  `value_number` and `unit` when parseable, `conditions` (dataset, setting, baseline — repeated
  attribute), `quoted_text`, `section`. Relations: Claim `EXTRACTED_FROM` Paper (existing type);
  Claim `ABOUT` ResearchConcept / Model / Method; Claim `ADDRESSES` Problem. Two new relation
  types, one new entity type, five new attributes.
- **Mapping to the benchmark shape.** X (subject) = `ABOUT` targets; Y (property) = `metric`;
  Z (conditions) = `conditions`; Δ (effect) = `value` with `claim_type`; C (context) = section and
  evidence. Reason for choosing this shape over the source's flat line: it is the shape the planned
  gold set uses, so the extractor can be graded by the existing harness.
- **Identity.** `(doi, section, sha(NORM(text)))`, the Problem rule. No similarity. Two papers
  stating the same thing are two claims; equivalence is a KGCS merge decision.
- **Number check (deterministic).** A claim with a `value` is valid only if that value appears in
  its `quoted_text` after `NORM`. Failure rejects the candidate with reason `value_not_in_quote`.
- **Where it sits.** A Problem mention remains a candidate of type Problem. A Claim is a sibling
  candidate from the same passage; `ADDRESSES` ties it to the Problem. The canonical Problem
  aggregates its claims, replacing the free-form `metric` / `baseline` attributes over time.
- **Phasing.** *Shadow:* extractor and number check write to the ledger only; measure precision,
  recall and number-check failure rate on a gold slice of the eight papers. *Admission:* a separate
  ADR decides routing, with the queue-volume measurement in hand. **D-3.1** No canonical admission
  in the first PR. Reason: D-0.5 means claims would all route to review; the volume must be known
  first. **D-3.2** The gold slice is authored for two papers first (the two the migration
  evaluation already grades). Reason: reuse the reconciled set and its reviewers.
- **Migration.** None in shadow. At admission, existing Problem `metric` / `baseline` attributes are
  left in place and marked superseded only where a claim with the same quote exists.
- **Tests.** Replay-client extraction is byte-stable; number check table; identity stable across
  whitespace and hyphenation variants (through `NORM`); ontology test still asserts all term sets
  are non-empty; shadow isolation test still passes (no canonical import).

### 5.9 Item 4b — Edge acceptance test, claim form

Once claims exist: an EXTENDS or CONTRADICTS relation must reference at least one claim on each
endpoint (`claim_refs`), and for CONTRADICTS the two claims must share `metric` or an `ABOUT`
target. A relation naming only a shared topic or concept is rejected. This is the source's
acceptance test stated in this ontology's terms. All CONTRADICTS candidates route to human review
by default (reason: measured low recall and specificity of model-proposed contradictions).

## 6. Deferred: item 9, standing debates

- **Entry condition.** Items 3 and 4b admitted, and at least one human-approved CONTRADICTS pair
  between claims that address the same Problem.
- **Sketch.** Not a node type. A read model in the projection: for a Problem, the claims that
  address it, split into sides by two-colouring the contradiction graph among them; if the graph
  is not two-colourable the debate is shown as multi-sided, not forced into two. Each side lists
  its claims with conditions, so a reader can see whether the disagreement is about data, setting
  or method. `GET /api/problems/{id}/debate`; one panel on the problem page.
- **Why not now.** Without claims the sides would be whole papers; without the acceptance test the
  contradictions would be similarity guesses.

## 7. Decision log

| Id | Decision | Reason |
|---|---|---|
| D-0.1 | The unread pilot document overrides this note where they conflict | It could not be read; do not override it blind |
| D-0.2 | Everything new enters as a candidate | ADR-0003 §1 |
| D-0.3 | Paths resolve from the governance delta, package resources or passed arguments | Owner constraint; delta is the one declared place |
| D-0.4 | Tests and the evaluation are model-free, network-free, clock-free | Owner constraint |
| D-0.5 | Admission gates unchanged | Prior owner decision |
| D-0.6 | One ADR amending ADR-0003 precedes items 2 and 3 | Ontology change |
| D-0.7 | States and reasons are closed enums | Fail at write time |
| D-1.1 | Source item is process state, never canonical | Not a fact about the world |
| D-1.2 | No lock file, no timeout gates | Writer lease exists; resumability replaces timeouts |
| D-2.1 | Evidence grade measures the read, not paper quality | Deterministic, not an opinion |
| D-3.1 | Claims are shadow-only until an admission ADR | Review-queue volume unknown |
| D-3.2 | Claim gold slice starts with the two graded papers | Reuse the reconciled set |
| D-4.1 | No new relation types; `same_idea` is a merge, `measures` is a claim, `applies` exists | ADR-0003 §2; avoid unlabelled review surfaces |
| D-5.1 | Log only non-clear routing decisions | A full log is the assignment table |
| D-6.1 | Three bad fits raise a proposal; taxonomy changes by pull request only | `taxonomy_hash` stability |
| D-6.2 | The human names the subtopic | No model call in a hashed decision |
| D-7.1 | Identity stays DOI / arXiv / Semantic Scholar / OpenAlex | Repositories are not a source type yet |
| D-8.1 | Reuse the 30-question set | One set, one owner review, comparable with R-3 |
| D-8.2 | Run on the draft set, stamp SHA and status, label provisional | Do not block measurement on approval |
| D-8.3 | Unanswerable questions excluded from ranking metrics | They test abstention |
| D-8.4 | No dense arm unless from committed vectors | Determinism |
| D-8.5 | Graph arm graded on ledger candidates | Canonical graph is near-empty by policy today |
| D-8.6 | No pass threshold | Avoid tuning to eight papers |
| D-8.7 | Items 4b and 9 wait on a measured gain | Spend on evidence |

## 8. Open points for the owner's review

1. Confirm D-0.3's reading of "the repo's deltas".
2. Share the pilot document and the review so D-0.1 can be closed.
3. Approve or amend `questions.v1.yml` (R-3 AC-11) so item 8's numbers stop being provisional.
4. Item 3's `claim_type` list and the two new relation names (`ABOUT`, `ADDRESSES`) are proposals
   for the ADR, not settled vocabulary.
