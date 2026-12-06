---
title: "ADR-0014: Real experiment tiers — brokered model access and curated datasets"
nav_exclude: true
---

# ADR-0014: Real experiment tiers — brokered model access and curated datasets

Status: Proposed
Date: 2026-12-06

## Context

ADR-0009 defined the evaluation sandbox: a generated script runs in a dedicated
Cloud Run Job with no network, no secrets, and a stdlib + NumPy/SciPy/
scikit-learn/pandas image. That isolation is correct, but it also means every
experiment is a **simulation**. The review gate therefore judges a simulation and
the workflow must say "inconclusive for real models". Staging runs on
2026-11-28/29 (`0f46e560`, `7b65c52a`) show the cost of that: a proposal such as
"Reduce LLM hallucinations with claim-level knowledge graph verification" could
only be simulated, so no human ever saw evidence about a real model or a real
dataset.

The owner wants the review gate to judge something real. The requirement is not
"remove the sandbox" — it is "let the sandbox reach a *narrow, metered* window
onto real models and curated data, chosen explicitly per proposal, with the human
approving the tier and its budget at the `approve_proposal` gate".

There is already a provider key in Secret Manager used by the API and every
LLM-calling Job. There is already a GCS bucket and a read-only-by-prefix identity
for the experiment runner. This ADR reuses both instead of inventing a second
credential surface.

## Decision

Introduce an explicit, recorded **experiment tier** on each evaluation. The
human chooses it (and its USD cap) at `approve_proposal`; the evaluation agent
records the tier, the resources actually used, and the measured cost.

| Tier | Name | What the sandbox may do | Default budget |
|---|---|---|---|
| 0 | offline simulation | today's behaviour: no network, no secrets, stdlib + ML libs, 5 min | unchanged |
| 1 | brokered models | the same sandbox, plus HTTP calls to an internal **broker** for an allow-listed chat/embedding model | 10 min, capped requests/tokens/USD |
| 2 | real data | Tier 1 plus a read-only curated dataset store and a longer time/memory budget | 20 min, capped as Tier 1 |

Tier 0 stays the default and never changes. A tier that is requested but whose
infrastructure is not applied degrades cleanly to Tier 0: the evaluation records
why, and the review gate labels the result "simulation only".

### The broker is an endpoint on the API, not a new service

The broker is mounted on the existing API service under
`/internal/experiments/broker/*`. The reason is the network path and the
credentials:

- the API already holds the provider key in Secret Manager and has egress to the
  provider; a new service would duplicate that credential and its rotation;
- the API already has an identity that Terraform manages, so the broker shares
  one rotation and one audit surface;
- the experiment Job reaches the broker through a **new, narrow egress path**
  added by Terraform (the experiment VPC currently denies all egress except the
  Private Google APIs VIP). The path is a single TCP/443 allow to
  `experiment_broker_cidr`, the broker endpoint's internal/PSC range. It is
  scoped to that one destination; the Job still has no route to Neo4j, the
  public internet, or the rest of the API. Until the owner sets that CIDR the
  rule does not exist and Tier 1 degrades to Tier 0.

The broker is **not an open relay**. A call is accepted only when *both* hold:

1. the caller presents a Google-signed identity token whose verified email is the
   experiment service account (`EXPERIMENT_BROKER_ALLOWED_CALLERS`), and
2. the request carries a **short-lived signed run token** minted by the worker
   for this one experiment (`run_id`, `experiment_id`, tier, allow-listed models,
   datasets, caps, `iat`, `exp`).

The run token is signed with `EXPERIMENT_BROKER_TOKEN_SECRET`, held in Secret
Manager and readable only by the API and the workflow worker (the API/ingest
identity). The sandbox receives the token — never the signing secret, never the
provider key. Generation/rotation is the existing automated secrets path
(ADR-0007); no person or agent handles a secret value.

### Caps are enforced server-side

The broker keeps a per-run ledger and enforces, on every call:

- max requests,
- max input tokens (pre-call estimate + post-call actual),
- max output tokens,
- max USD (estimated from a configured price table),
- wall-clock from token issuance.

An over-cap call is rejected with a stable error code (`cap_requests`,
`cap_input_tokens`, `cap_output_tokens`, `cap_usd`, `cap_wall_clock`) and a
message naming the cap. The token caps are bounded above by server-configured
maxima, so a compromised worker cannot mint an unbounded budget. Every accepted
call is logged as `run_id`, `model`, token counts, cost and cumulative usage.
Prompts are not logged; they are the only egress and are bounded by the caps.

The ledger is in-memory per broker instance and the broker service is pinned to a
single instance for now. A durable multi-instance ledger is a named follow-up;
until then the cap is authoritative only if the broker does not scale out. This
is recorded honestly rather than claimed.

### Datasets are curated, versioned and read-only

`config/experiment_datasets.json` is the manifest: name, task, version, licence,
source and file, with a SHA-256. The experiment image bundles tiny public
fixtures (`factoid_qa_tiny`, `kg_link_prediction_tiny`) and can load a larger
subset from a read-only datasets bucket/prefix when Terraform grants it.
`experiment_io.datasets.load(name)` refuses a name absent from the manifest, a
file whose hash does not match, or a dataset whose infrastructure is not present.
A generated Tier 2 script must not invent data: the prompt forbids it and the
observed dataset names are recorded.

### The code-generation contract carries the tier

The evaluation prompt now states the granted tier and exactly what the helpers
provide (`experiment_io.llm`, `experiment_io.datasets`), forbids inventing data
when a real dataset is granted, and requires the script to report the models and
datasets it actually used. The plan distinguishes what was measured on real
models/data from what remains assumed.

### Verdict and provenance

`EvaluationResult` and `ExecutionProvenance` carry an `ExperimentEvidence`:
tier, tier label, real-evidence flag, models used, dataset names + versions,
measured-on and assumed lists, and the usage/cost summary. The agent-provenance
envelope carries the same block.

- A Tier 1/2 result whose experiment ran is labelled **real models / real data**
  and may reach a `promising` verdict.
- A Tier 0 result is labelled **simulation only**; its verdict is capped at
  `inconclusive`, so the recommendation at `review_evaluation` is never stronger
  than inconclusive.

### UI and budgets

At `approve_proposal` the gate shows the requested tier, the available models and
datasets, and an editable USD cap; the decision is recorded in the checkpoint's
`edited_data` as `experiment: {tier, models, datasets, budget_usd}`. At
`review_evaluation` the gate shows tier label, models/datasets used, request and
token counts and cost. Brokered spend is added to the cycle's per-cycle USD cap,
so a cycle stops with `stopped_by_budget` when real experiments exhaust it.

### Deploy checks

`agentic-kg sandbox-check` gains a Tier 1 probe (one tiny brokered completion and
embedding, then one deliberately over-cap call that must be rejected) and a
Tier 2 probe (load a tiny dataset). Each probe is **skipped with a notice** until
its infrastructure exists, so deploy is never green on a capability it did not
exercise.

## Rationale

The isolation boundary is preserved; only a metered, identity-gated window is
added. The human explicitly chooses the tier and budget, which keeps the cost and
the "real vs simulated" distinction a human decision rather than an agent
default. Recording the tier and usage in both the result and provenance makes the
review gate's evidence auditable instead of a prose claim.

The broker lives on the API because that is where the provider credential already
lives and is rotated. A second service would add a second secret, a second
rotation, and a second network path for no security gain; the experimental
network path is narrowed to the broker endpoint either way.

## Alternatives Considered

### Give the sandbox the provider key directly

Rejected: the generated script is untrusted. A key in the sandbox can be
exfiltrated regardless of egress rules, and it has no per-run caps.

### Let the sandbox reach the public internet

Rejected: that is not a window, it is a door. There is no allow-list, no cap and
no audit.

### A new broker Cloud Run service

Rejected for this PR: it duplicates the provider credential and its rotation and
requires a second identity/network path. The API endpoint is the smaller surface
with the same controls. It remains a valid future split if the API's egress or
identity must differ from the broker's.

### Bundle real datasets in the image forever

Rejected as the only mechanism: the image would grow without bound and every
dataset addition would be an image release. Tiny fixtures are bundled; larger
subsets are downloaded read-only from the datasets bucket.

## Security Review

### Prompt injection through dataset contents

Dataset text is untrusted input to the generated script, and a generated script
is untrusted too. The broker does not execute or interpret prompts; it forwards
them to the provider and meters them. The experiment still runs in the isolated
Job, cannot read secrets, and cannot reach anything except the broker and its own
GCS prefix. A dataset therefore cannot cause the sandbox to gain a capability it
did not already have. The review gate shows the dataset names/versions so a human
can judge provenance.

### Exfiltration through the broker

Prompts are the only egress. They are capped (requests, input/output tokens,
USD, wall clock) and logged by size/model/cost, never by content. The broker
allows only an allow-listed model set on an allow-listed dataset set, and it is
callable only with the experiment identity and a valid short-lived run token.
There is no arbitrary URL, no arbitrary host, and no response size beyond the
token cap. A script can send dataset text to a model, which is the intended
capability; it cannot send it anywhere else.

### Cost runaway

Caps are enforced per call, not per run-end. The USD cap is computed from the
configured price table; the token caps bound the input/output; the wall-clock cap
bounds a slow loop. The run token is short-lived and single-experiment. A script
that loops until a cap hits stops with a named error and its usage is recorded,
so the cost is visible at the gate and in the cycle budget.

### Why the sandbox still has no secrets

The sandbox holds a run token, which authorizes exactly one tier-capped
experiment and expires. It never holds the signing secret, the provider key, the
Neo4j credential, or an application identity. Even a fully compromised script can
only spend its own approved budget on its own allow-listed models; it cannot mint
another token, read another run's data, or call any other service.

## Consequences

### Positive

- The review gate can judge real-model / real-data evidence.
- Cost and the simulated-vs-real distinction are explicit, human-approved and
  recorded.
- Tier 0 is unchanged; every new capability degrades to it when infra is absent.
- The sandbox keeps its no-secrets, no-general-network guarantee.

### Negative / Tradeoffs

- One new secret, one new egress path, one new bucket/grant and new env are
  required from the owner before Tier 1/2 work.
- The broker's in-memory ledger is single-instance until a durable ledger lands.
- Provider prices are a configured estimate, not a bill.

### Risks

- A dataset licence could be mis-recorded; the manifest is reviewed and the gate
  shows the name/version.
- A provider price change could make the USD estimate stale; the price table is
  configuration and is reviewed with the models.
- If the experiment VPC egress allow is too broad, the sandbox gains more than
  the broker; Terraform scopes it to the broker endpoint and the ADR records it.

## Impacted Areas

- [ ] Product
- [ ] Domain model
- [x] Data architecture (dataset manifest + read-only prefix)
- [x] AI architecture
- [ ] Domain-specific systems (see governance delta)
- [x] Integrations (provider broker)
- [x] UX (tier/budget gate, usage display)
- [x] Security/privacy
- [x] Implementation
- [x] Documentation

## Owner actions (exact)

`terraform apply` is required before Tier 1/2 are live; nothing in this PR is
applied. The apply must:

1. create Secret `EXPERIMENT_BROKER_TOKEN_SECRET` and run the generated-key
   rotation. Terraform seeds the container with the public placeholder
   `unset-seed-not-a-signing-key`, which the broker treats as "not configured",
   and creates `agentic-kg-rotate-broker-token-<env>` (identity with only
   `secretVersionAdder`). Run `rotate-experiment-broker-token.yml` to install a
   generated version (ADR-0007 automation; the value never enters state or a
   workflow), then set `experiment_broker_url`;
2. grant `roles/secretmanager.secretAccessor` on that secret to the API service
   identity and the workflow/ingest Job identity (never the experiment SA);
3. add the experiment VPC egress allow to the broker endpoint (scoped, TCP 443);
4. create the datasets bucket + read-only `objectViewer` grant for the
   experiment SA scoped to the datasets prefix;
5. set `EXPERIMENT_BROKER_URL`, `EXPERIMENT_BROKER_AUDIENCE`,
   `EXPERIMENT_ALLOWED_MODELS`, `EXPERIMENT_DATASETS_*` and the tier caps on the
   API and the workflow Job;
6. keep the experiment Job's time/memory within the tier maxima (Tier 2 needs a
   longer Job timeout than the current 300 s).

Until the apply, `sandbox-check` reports the Tier 1/2 probes as `skipped` and an
evaluation that requests them degrades to Tier 0 with the reason recorded.

## Related Documents

- `docs/operations/experiment-execution-runbook.md`
- `llm/governance/adr/0007-machine-only-secrets.md`
- `llm/governance/adr/0009-cloud-run-job-execution-backend.md`

## Related Issues / PRs

- PR: `feat: real experiments — brokered model access and curated datasets
  (experiment tiers)`

## Supersedes

None.

## Superseded By

None.
