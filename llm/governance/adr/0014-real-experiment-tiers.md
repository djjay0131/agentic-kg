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

> **Superseded 2026-12-06.** The broker is now its own internal-only service,
> not a router on the API; see the Amendment below for why and for the concrete
> network path. This section records the original decision.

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

The ledger is **durable** (amended 2026-12-06; see the Amendment below). One
`:Canon__ExperimentLedger` node per run lives in the same application namespace
as `:Canon__AgentRun`. Each call atomically *reserves* its projected cost before
the provider call and *settles* the actual usage after it; a reservation that
would cross a cap is rejected. Two API instances therefore cannot both spend the
same remaining budget, and a restart does not forget spend.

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
- The ledger adds one Neo4j node per run in the application namespace; it is durable across instances and restarts.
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

After the amendment the owner action is **one reviewed switch per tier**; the
step-by-step procedure is
`docs/operations/enable-real-experiments-runbook.md`. In outline:

1. set `experiment_tier1_enabled = true` (and, for Tier 2,
   `experiment_tier2_enabled = true` plus the datasets bucket) and apply. This
   creates the dedicated internal broker service, its identity, the scoped
   secret/provider/Neo4j grants, the experiment-SA `run.invoker` grant, the
   signing-secret container and rotation Job, and the private
   `*.<region>.run.app` DNS zone. The plan is add/change only, 0 destroy;
2. run `rotate-experiment-broker-token.yml` to install a generated signing
   version (the broker refuses the public placeholder seed). The broker accepts
   the current and the previous version for the token TTL;
3. run `sandbox-check` in the ingest Job and read the Tier 1/Tier 2 probe
   verdicts. `skipped` means the infrastructure is not present; the deploy is
   not green on a capability it did not exercise;
4. the tier is then available at `approve_proposal`, where a human still picks
   the tier and USD cap. To make it the default for unattended cycles set
   `experiment_default_tier`.

Until the apply, `sandbox-check` reports the Tier 1/2 probes as `skipped` and an
evaluation that requests them degrades to Tier 0 with the reason recorded.

## Amendment 2026-12-06 — durable ledger, a concrete network path, and one switch

PR #175 shipped the tiers disabled by default. Two gaps stopped the owner from
enabling them safely; this amendment closes both and makes enabling a single
reviewed apply.

### 1. The ledger is durable and atomic

The in-memory, single-instance ledger is replaced by
`:Canon__ExperimentLedger` in the Neo4j application namespace (beside
`:Canon__AgentRun`; never canonical graph content). The broker calls
`reserve(run_id, projected_cost, caps)` before the provider call and
`settle(run_id, actual_usage)` after it. Reserve is a single Cypher
check-and-increment: it locks the run node, tests every cap against **settled +
reserved** spend, and only then increments the reservation. Consequently:

- two broker instances racing the same run cannot both pass a cap;
- a restart or scale-out does not lose the per-run request/token/USD totals;
- an over-cap provider response is settled and marks the run `over_cap`, so
  every later call is refused;
- a provider failure releases the reservation, so spend that never happened
  does not block later calls.

The run token still names exactly one `run_id`; the ledger is the source of
truth for the remaining budget, not the token. Token replay within its TTL can
only spend that run's remaining budget, and expiry is enforced.

### 2. The network path is a dedicated internal broker over Private Google Access

Of the three candidates, this amendment chooses **(b), a dedicated broker Cloud
Run service**:

- **(a) the API's `*.run.app` URL** was rejected. The API's ingress is public
  today because the deploy smoke/E2E checks call it from GitHub Actions;
  switching it to `internal` would break those checks, and narrowing only some
  routes is not an ingress setting.
- **(c) PSC** was rejected as unnecessary infrastructure for one service.
- **(b)** keeps the broker's provider credential and signing secret off the
  user-facing API, gives it its own service account, and lets ingress be
  internal-only with a single machine caller.

The path is concrete:

- the broker runs the same image with only `agentic_kg_api.broker_app:app`
  mounted, as service `agentic-kg-broker-<env>`, ingress
  `INGRESS_TRAFFIC_INTERNAL_ONLY`;
- the broker identity `agentic-kg-broker-<env>` holds only: `secretAccessor` on
  the signing secret, the provider keys and the Neo4j credential (for the
  ledger), and `compute.networkUser` on the application subnet;
- the experiment service account gets `roles/run.invoker` on exactly that
  service; the workflow/ingest identity also gets `run.invoker` because it
  mints the token, reads the authoritative usage, and runs the deploy
  `sandbox-check` probe. Both already hold the signing secret, so neither gains
  a capability it did not have; the run token is what bounds spend. The
  ID-token audience on both sides is the service's deterministic
  `https://SERVICE-PROJECT_NUMBER.REGION.run.app` URL;
- the experiment VPC keeps its deny-all egress and its existing Private Google
  Access allow; a private DNS zone resolves `*.<region>.run.app` to
  `private.googleapis.com`, so the Job reaches the broker without a public
  route and without a new firewall range. IAM, not address range, is what
  limits the Job to this one service.
- the worker identity runs in the ingest Job on the **application** VPC, so the
  same Private Google Access path must exist there too. The shared application
  subnet has Private Google Access off, so the ingest Job gets its own small,
  Tier-1-gated egress subnet in the application VPC with Private Google Access
  on (its CIDR added to the Neo4j ingress allow so the Job keeps its database
  path), and a private DNS zone for the broker's hostname resolves it to the
  Private Google Access VIP. Without it the internal-only broker answers the
  worker/probe with the Google Frontend's HTML "404 Page not found" before a
  container is reached, as the 2026-12-09 staging deploy showed. The DNS zone
  is scoped to the one broker hostname so the rest of the application VPC's
  `*.run.app` resolution is unchanged.

The experiment VPC still has no route to Neo4j or the application network, and
the user-facing API is unchanged *except* that it no longer mounts the broker
router. `experiment_broker_cidr` remains only as an optional future PSC path
and is empty by default.

### 3. Rotation accepts current + previous, and never uses the seed

The signing secret is still created only by Terraform (container + unusable
public placeholder seed) and installed only by the automated rotation Job,
which generates it in-process. The broker refuses the placeholder as a signing
key. Rotation keeps the current and the previous version enabled and maintains
a `previous` Secret Manager alias (metadata only); the broker loads the current
key from `:latest` and the previous key through the alias, so a token minted
just before a rotation still verifies for its short TTL. Versions older than
the previous are disabled. No token is logged and none is stored in
`EvaluationResult` or the provenance envelope.

### 4. One switch per tier

`experiment_tier1_enabled` creates and wires the broker, its identity, its
scoped grants and the private DNS zone; `experiment_tier2_enabled` also exposes
the curated-read-only dataset store. Both default to `false`. The exact
enablement order (apply, rotate, sandbox-check, read the probes) is in
`docs/operations/enable-real-experiments-runbook.md`.

### 5. Prices are data

The per-model price table is `config/experiment_model_prices.json`, reviewed
with the model allow-list. A model with no entry is rejected (fail closed)
rather than priced at zero; an operator can override a single price with
`EXPERIMENT_MODEL_PRICES` without editing the file.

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
