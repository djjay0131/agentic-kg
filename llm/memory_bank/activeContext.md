# Active Context

Last updated: 2027-01-02

> Newest entries at the top. History through 2026-07 lives in
> [`archive/activeContext-through-2026-07.md`](archive/activeContext-through-2026-07.md)
> (moved there by a `memory:revise` on 2026-09-17). Keep this file under ~200
> lines — archive again rather than letting it sprawl.

## Live extraction recording committed and baseline rerun (2027-01-02, T89)

`feat/baseline-live-recording` commits the owner-approved recording run
`53333073504` (`record-extraction.yml`, mode record, `max_usd=25`, on `c0c962e`)
and reruns the retrieval baseline on it.

- **Fixture + summary.** `docs/ground-truth/extraction-recording.json` (130
  responses) and `extraction-recording.summary.json` (130 calls, 8 papers,
  `gpt-6.2-sol`, reasoning effort medium, 265,858 input / 174,796 output
  tokens, $2.279676, recorded 2027-01-02T18:11:58Z) are committed at the path
  `agentic_kg.paths` resolves. Checked for headers/keys before commit.
- **Baseline rerun.** Seed 0, same fixture inputs as `retrieval-baseline.yml`,
  plus `--graph-recording`. No `ReplayMiss`. Arm B has ledger candidates for
  8 of 8 papers (was 4 of 8).
- **Report.** New `docs/evaluation/retrieval-baseline-live-53333073504.md`
  (provisional `retrieval-baseline-56629cf3.md` unchanged). Passage nDCG@10:
  A 0.686, B 0.497, C 0.651; paired fused−full-text C−A −0.035
  [−0.163, +0.087]. Under D-8.7 the gain is not distinguishable from zero;
  D-8.7 is not applied. Report renderer now reads a sibling
  `<stem>.summary.json` and an optional `--recording-run-id` into a recording
  details block.
- **Tests.** Offline deterministic test that the committed recording replays
  every baseline prompt (no `ReplayMiss`, 8/8 coverage); renderer summary test.

## Live-extraction recording: estimate/record workflow + baseline replay (2026-12-28, T87)

`feat/live-extraction-recording` adds the authorized recording path for the
retrieval baseline's graph arm without committing a recording yet.

- **Shared prompt enumeration.** `migration/ingestion/replay.py` exposes
  `iter_requests`; the legacy replay, the estimate and the live recording all
  send the same (paper, chunk, extractor) prompts in the same order.
- **Offline estimate.** `python -m agentic_kg.migration.ingestion.recording
  --estimate-only` prints calls, input tokens, max output tokens and the
  worst-case USD estimate from the reviewed price table (`config/`); it
  constructs no provider client. The committed corpus estimates 130 calls,
  279,563 input tokens, 130×16,384 max output tokens, $21.858326 worst case.
- **Manual workflow.** `.github/workflows/record-extraction.yml`
  (`workflow_dispatch`: `mode` estimate|record, `max_usd` default 10) fetches
  the provider key through the existing `gh-ci-vendor-keys-staging` WIF path
  (step-scoped, masked), refuses above the estimate cap, meters spend with
  provider usage, stops at `max_usd`, saves via `save_recording`, and uploads
  the fixture plus a run summary. It never pushes or opens a PR.
- **Replay wiring.** The fixture path resolves through `agentic_kg.paths`;
  `retrieval_baseline --graph-recording` uses `replay_client_from_file` with
  importer replay as fallback, and `ReplayMiss` remains a hard error.
  `retrieval-baseline.yml` gains an optional `use_recording` input.
- **Tests.** Offline estimate snapshot; fake-recording baseline/replay;
  `ReplayMiss` on an unrecorded prompt; budget refusal/stop; fixture contains
  only request-key → response mappings.

## Broker 500 after #187: settle Cypher + legible errors (2026-12-28, T85)

`fix/broker-chat-500` fixes the staging Tier 1 chat probe 500 (`Internal Server
Error`) that appeared once #187 made the provider call succeed.

- **Cause.** `Neo4jLedger._SETTLE` (and `_RELEASE`) used `max(0, expr)` in
  Cypher; Neo4j's `max()` is a single-argument aggregate, so `settle` raised an
  unhandled Cypher error on the first successful chat. `_release` swallowed the
  same error as a warning, so the earlier provider 400 only showed as a 502.
  Both queries now clamp with `CASE WHEN ... > 0 THEN ... ELSE ... END`; the
  ledger integration test is run by the integration-tests workflow.
- **Legible 500.** Broker chat/embed/usage routes catch unexpected exceptions,
  `logger.exception` them, and return JSON
  `{"detail": "broker_internal_error: <Type>: <message, <=300 chars, secrets redacted>"}`.
- **Reasoning response hardening.** `message.content` may be `None`, a list of
  parts, or a string; usage may carry `completion_tokens_details.reasoning_tokens`
  without `completion_tokens`. Parsing handles all; an invalid
  `LLM_REASONING_EFFORT` is a `BrokerProviderError`, not a raw `ValueError`.
- **Terraform + diagnose.** `local.llm_env` is injected into the broker service
  too (needs one apply), and `gcp-diagnose` prints the broker's last 50
  ERROR/WARNING entries from 24 h (timestamp/severity/message/exception only).

## Broker chat request for reasoning models + probe budget (2026-12-28, T84)

`fix/broker-reasoning-chat-params` fixes the staging Tier 1 chat probe 400
(`provider_http_error: provider chat failed (400)`) on `gpt-6.2-sol`.

- **Request shape mirrors the main client.** `OpenAICompatibleProvider.chat` sends
  `max_completion_tokens` (not `max_tokens`), passes `reasoning_effort` from
  `LLM_REASONING_EFFORT` (default `medium`), and sends `temperature` only when the
  effort is `none`, matching `agentic_kg.extraction.llm_client`. Reasoning tokens
  are inside OpenAI's `completion_tokens`, so the broker still charges them as
  output tokens and against `max_output_tokens`.
- **Provider errors say why.** A >= 400 response includes a sanitised, ~300-char
  excerpt of the provider's error (`error.code`/`error.message`, or `detail`),
  with any configured key redacted; applied to chat, embeddings and Anthropic.
- **Probe leaves reasoning room.** The Tier 1 chat probe now asks for 256 tokens
  (within its 2000 `max_output_tokens`/0.05 USD caps) and accepts an empty 200
  response, since the probe checks reachability and auth.
- **Tests.** Fake `httpx.MockTransport` request-shape/error/redaction tests
  (OpenAI chat + embeddings, Anthropic) and an empty-content 200 probe test.

## Tier 1 probe: worker/ingest VPC could not reach the internal broker (2026-12-10, T82)

`fix/broker-tier1-404` fixes Deploy Master 48425176079: `sandbox-check` in the
ingest Job reported `Tier 1 chat probe failed (404)` with an HTML
`Error: Page not found`. The HTML is the Google Frontend page, not FastAPI
(JSON 404) or the Next.js UI, so the request never reached a container. The
route/prefix (`/internal/experiments/broker/chat`), the broker entrypoint
(`agentic_kg_api.broker_app:app`) and `EXPERIMENT_BROKER_URL` were all correct.

- **Root cause is the network path, not the route.** The broker is
  `INGRESS_TRAFFIC_INTERNAL_ONLY`. ADR-0014 built the Private Google Access path
  only for the *experiment* VPC. The ingest/worker Job (which mints the token,
  reads usage and runs the deploy probe) runs on the *application* VPC, whose
  shared `default` subnet has Private Google Access **off** and no private DNS
  for `*.run.app`, so its call left over managed egress and Cloud Run refused it
  at the frontend (404 before a container). The staging plan proved PGA was off.
- **Fix.** Terraform gives the ingest Job its own small, Tier-1-gated egress
  subnet in the application VPC with Private Google Access on (CIDR added to the
  Neo4j ingress allow so its database path is unchanged), plus a private DNS zone
  on the application network scoped to the single broker hostname resolving it to
  the Private Google Access VIP (`199.36.153.8-.11`). The broker stays
  internal-only and IAM-only; no shared subnet is imported. Apply required.
- **Tests.** Build the broker app from the Terraform `args` module path and
  prove the probe's chat path is a non-404 route with a stubbed upstream; prove
  every probe URL is a route on that production app; pin the application-VPC
  DNS + PGA egress-subnet wiring; and report a Google-Frontend 404 as "did not
  reach a container" instead of implying a route bug.

## In-app user management: roles replace the IAP allowlist (2026-12-09, T79)

`feat/in-app-users` (ADR-0016, spec `llm/features/in-app-users.md`) moves staging
authorisation from Terraform's per-email IAP allowlist into the application. IAP
still authenticates every request (ADR-0012 transport unchanged); the app decides
who is authorised and with which role.

- **Data model** in the Neo4j application namespace (never canonical, never a
  KGCS candidate): `App__User`, `App__AccessRequest`, append-only
  `App__UserAudit`. Email is normalised and unique; at most one pending request
  per email; schema version 9 adds the constraints via `SchemaManager`.
- **Roles** viewer < reviewer < admin, enforced server-side by one global
  FastAPI dependency and an explicit route table. An unauthorised verified IAP
  identity gets `403 not_authorised` everywhere except `/api/me`,
  `/api/auth/me`, `/api/access-requests*`. Store down → `503`. Last-admin and
  self-demotion guards → `409`. `AUTH_MODE=dev` still maps `X-User-ID` to an
  admin. **Approvals are human decisions:** each rule has a `human_required`
  marker; a machine caller (Cloud Run ID token, no IAP assertion) gets
  `403 human_required` on review/research-gate/checkpoint/retry/admin routes
  whatever its role. Machine callers default to `viewer` and may use only the
  explicit `MACHINE_ALLOWED_ROUTES` set (`POST /api/search`,
  `POST /api/agents/workflows`, `DELETE /api/agents/workflows/{run_id}`).
- **Endpoints**: `GET /api/me`, `POST /api/access-requests`, and admin
  `/api/admin/users` + `/api/admin/access-requests`.
- **Bootstrap without committing emails**: Terraform passes
  `APP_ADMIN_BOOTSTRAP` / `APP_BOOTSTRAP_REVIEWERS`; staging derives them from
  the already-public `app_allowed_members` and always seeds the Playwright e2e
  service account as a reviewer. Bootstrap is idempotent, audited, never demotes.
- **IAP** gains `app_open_sign_in` (staging **false** in this change): it can
  grant `allAuthenticatedUsers` instead of the per-email list, but opening
  sign-in is a separate one-line follow-up after the users exist, so this PR's
  plan destroys zero per-email bindings. Deployment order: apply bootstrap env
  from the branch first (image in `ignore_changes`), merge, then flip
  `app_open_sign_in = true`. If code deploys before the env, the API logs one
  ERROR and returns `503 authorisation_not_bootstrapped` (`/ready` reports
  `authorisation_bootstrapped: false`), never a silent 403. Runbook:
  `docs/operations/adding-a-tester.md`.

## Slow-starting worker + retryable dispatch failure (2026-12-07, T75)

`fix/dispatch-watchdog-late-worker` fixes the staging run e3c5d87e: a
`select_problem` decision dispatched at 03:19:00.7 started its worker at
03:21:14.8, 134 s after dispatch and 14 s after the old 120 s watchdog had
already failed the run.

- **Late worker wins.** A watchdog failure is now a distinct recoverable state
  (`failure_kind=dispatch_watchdog`, `retryable=true`), not an error. When the
  dispatched worker finally reports its start/heartbeat, it clears that specific
  failure under the revision compare-and-set and proceeds to the next gate.
- **Watchdog is evidence-based.** Default 300 s
  (`WORKFLOW_DISPATCH_WATCHDOG_SECONDS`) plus a 600 s hard ceiling
  (`WORKFLOW_DISPATCH_HARD_CEILING_SECONDS`). `POST .../jobs/<job>:run` returns
  an Operation, not an Execution; the watchdog now resolves it with the #173
  helpers (`is_operation` / `operation_execution_name` / `ExecutionOperationError`)
  and persists `job_operation` beside the resolved `job_execution`. A pending
  operation is still starting; a done operation with `error` fails retryable
  naming that error; a done operation's response Execution is read and judged.
  Nothing waits for the hard ceiling when the platform already says it failed.
  The pre-start lease no longer expires a run whose worker never started.
- **Ownership is shape-aware.** The stored operation/execution name and the
  worker's short `CLOUD_RUN_EXECUTION` are normalised to the execution short
  name; a worker for the same run id may clear the watchdog when the stored name
  cannot be resolved (an operation), and a genuinely different resolved
  execution (a superseded retry) is refused. This is the review fix: comparing
  the raw operation path to the short name never matched on staging.
- **Retry step.** `POST /api/agents/workflows/{id}/retry` (UI: Retry step) and
  `WorkflowRunner.retry_step` re-dispatch the same step from the saved decision
  without re-asking the gate: start (ranking), select_problem (continuation),
  approve_proposal (evaluation), review-approve (synthesis). Real errors are
  refused (409).
- **Latency.** Dispatch-to-worker-start seconds are stored per step and appended
  to the activity log; no T73 latency summary exists on master, so this only
  logs.
- Tests: real Cloud Run Admin v2 Operation/Execution fixtures over the real
  `CloudRunJobClient` and an `httpx.MockTransport` (late short-named worker
  clears an operation-named failure; pending operation past the soft bound;
  done operation with an error; done operation resolving a failed execution;
  superseded worker refused after Retry), plus the compiled-graph retry and the
  API mirror.

## Warm staging + faster cold start + deploy latency check (2026-12-07, T73)

`perf/staging-warm-and-latency-check` fixes the "first visit after idle is
15-25 s of Loading..." measured on 2026-12-06. The cost was scale-to-zero, not
warm latency (0.4 s page, 0.1-0.3 s API).

- **Warm instances.** `infra/envs/staging.tfvars` sets `api_min_instances = 1`
  and `ui_min_instances = 1`. Both services set `cpu_idle = true` (required to
  keep the throttled/idle-rate billing once `resources.limits` is set) and
  `startup_cpu_boost = true`; each gains a startup probe (API → `/health`,
  UI → TCP 3000, because the UI's `/health` proxies to the API).
- **Cheap cold start anyway.** The API lifespan now schedules the workflow
  runner build and `reconcile_stale_runs` in a background task; `/health` is a
  lightweight liveness probe that never touches Neo4j and `/ready` is the deep
  check. Heavy imports (LLM SDK path, extraction pipeline, review queue /
  matching agents → langgraph) are deferred until used. Module import dropped
  from ~1.88 s to ~1.44 s (cumulative importtime); lifespan startup is now
  sub-millisecond instead of awaiting Neo4j + reconcile.
- **Measured in CI.** `agentic-kg latency-check` runs in the staging ingest Job
  after a deploy (private API, same identity as llm-check). It reports cold
  TTFB (not gating) and median/p95 of ~20 warm requests to stats/problems/
  workflows/graph, fails the deploy only when warm p95 exceeds
  `STAGING_LATENCY_P95_THRESHOLD_MS` (default 2000), and prints a table to the
  job summary. UI TTFB is measured by the IAP post-deploy job.
- **Observability.** The request middleware emits one JSON `http_request` line
  (route template, status, duration_ms, `cold_start` on an instance's first
  non-probe request). Terraform adds a log-based distribution metric and a
  Cloud Monitoring dashboard (latency p50/p95 by route, instance count,
  startup latency, 5xx). Console link:
  `docs/operations/observability.md`.

## Broker hardening — durable ledger + a concrete Tier 1 path (2026-12-06, T72)

`feat/experiment-broker-hardening` closes the two gaps that kept the merged
ADR-0014 tiers from being safe to enable. Every tier stays off by default.

- **Durable ledger.** The broker's per-run ledger moved from process memory to
  `:Canon__ExperimentLedger` in the Neo4j application namespace, beside
  `:Canon__AgentRun`. `reserve()` is one Cypher check-and-increment over settled
  + reserved spend; `settle()` reconciles actual usage; a failed provider call
  releases the reservation. Two Cloud Run instances racing one run cannot both
  pass a cap, and a restart does not forget spend.
- **Concrete network path (ADR-0014 amendment, option b).** The broker is now a
  dedicated internal-only Cloud Run service (`agentic_kg_api.broker_app`, same
  image). Its identity has only the signing secret, provider keys and the Neo4j
  credential for the ledger. The experiment SA is the only `run.invoker`; the
  experiment VPC resolves `*.run.app` to the Private Google Access VIP it is
  already allowed to reach. The user-facing API no longer mounts the broker
  router. `experiment_broker_cidr` stays empty; the old PSC rule is optional.
- **Rotation accepts current + previous.** The broker verifies with the current
  key and the `previous` Secret Manager alias, so a rotation does not kill a
  token minted seconds earlier; versions older than the previous are disabled.
  The public seed is refused as a signing key and no token is logged or stored
  in an `EvaluationResult`.
- **One switch per tier.** `experiment_tier1_enabled` / `experiment_tier2_enabled`
  (both false) create and wire the broker and datasets. The owner procedure is
  `docs/operations/enable-real-experiments-runbook.md`: apply, rotate, run
  `sandbox-check` and read the Tier 1/2 probe verdicts, then use the tier.
- **Prices are data.** `config/experiment_model_prices.json` is the reviewed
  table; a model with no entry is rejected (fail closed).

## Real experiment tiers — brokered models + curated datasets (2026-12-06, T71)

`feat/real-experiment-tiers` (ADR-0014) lets the evaluation step run **real**
experiments instead of only simulations, chosen per proposal by an explicit,
recorded tier the human approves with its budget.

- **Tiers.** Tier 0 is today's offline simulation and the default. Tier 1 adds
  metered chat/embedding access through an internal broker; Tier 2 adds curated,
  manifest-versioned datasets and a longer time/memory budget. A tier whose
  infrastructure is absent degrades to Tier 0 and the gate records why.
- **Broker, not an open relay.** The sandbox holds only a short-lived signed run
  token; the broker verifies the experiment service identity *and* the token,
  then enforces per-run request/input/output/USD/wall-clock caps and logs each
  call by model/tokens/cost (never prompt content). The provider key stays in
  the platform. `/internal/experiments/broker/*` is on the API; Terraform adds a
  single TCP/443 egress allow to the broker CIDR.
- **Datasets.** `config/experiment_datasets.json` records name/task/version/
  licence/source/hash. Tiny fixtures are bundled in the experiment image;
  larger subsets are read-only from the datasets bucket. `experiment_io.datasets`
  refuses an unknown name, a hash mismatch or a missing file.
- **Code prompt.** States the granted tier and the `experiment_io.llm` /
  `experiment_io.datasets` helpers, forbids inventing data when real data is
  granted, and requires the script to report models/datasets actually used.
- **Evidence.** `EvaluationResult`/`ExecutionProvenance`/the provenance envelope
  carry tier, models, dataset versions, measured-on vs assumed, and usage/cost.
  Tier 0 is labelled "simulation only" and its verdict is capped at
  `inconclusive`; a real Tier 1/2 run is labelled real evidence.
- **Budgets + UI.** The approve_proposal gate renders tier/models/datasets and an
  editable USD cap; review_evaluation shows usage/cost and measured-vs-assumed.
  Brokered spend is added to the cycle's per-cycle USD cap.
- **Deploy.** `sandbox-check` gains a Tier 1 probe (chat+embed and an over-cap
  call that must be rejected) and a Tier 2 probe (load a fixture), skipped until
  the infra exists. Terraform is code-only here; the owner apply list is in the
  ADR. No terraform apply, no IAM change, no secret value read in this PR.

## Tolerant experiment output + workflow list/detail performance (2026-11-28, T70)

`fix/tolerant-experiment-output` fixes the run after #173 that reached
`review_evaluation` with no evaluation result and then failed: the generated
script printed `{"metrics": {"accuracy": "inconclusive"}}`, and
`_interpret_results` fed the word into `MetricResult(value: float)`.

- **Reading is tolerant.** `agents/experiment_output.py` scans stdout and the
  backend's `metrics.json` for any complete JSON object (extra text, several
  lines, truncated/malformed JSON, non-UTF-8 bytes, 2 MB output). Finite
  numbers, numeric strings and bools become metrics; lists, dicts, null,
  words and `NaN`/`Infinity` are preserved as text metrics/observations with
  `parse_notes`. Nothing raises.
- **Writing has a contract.** `agents/experiment_io.report(metrics=...)`
  prints one JSON object and moves non-numeric metric values into `notes`;
  the experiment image copies it to `/app` (`PYTHONPATH=/app`) and the code
  prompt asks the script to call it.
- **No interpretation crash.** `EvaluationAgent.run` wraps interpretation and
  provenance; any error becomes `EvaluationResult(failure_kind=
  "interpretation", retryable=True)` at the review gate, with the raw
  stdout/stderr excerpt, and `build_recommendation` offers `retry`.
- **Schema audit.** `MetricResult` (script output) routes a word to `notes`;
  `RankedProblem`/`RankedProblemScore`/`ContinuationProposal`/
  `EvaluationResult` coerce numeric strings/bools and default a non-numeric
  value instead of raising. Out-of-range *numbers* still fail validation.
- **List/detail cost.** `GET /api/agents/workflows` now uses one metadata
  query (`sweep_and_list_workflows`), not `get_status` per run; the detail
  endpoint does one checkpoint load (`get_workflow_snapshot`). The lease and
  dispatch sweeps read one metadata snapshot, and both endpoints log timing.
  A test bounds store calls per request.
- **Tagged runs.** The default list hides runs with a `tag` (deploy/e2e);
  `include_tagged=true` shows them and `tag=<name>` filters one suite. The UI
  has a "Show test runs" toggle.
- **Deploy.** Changes to `experiment_io.py` trigger the experiment image
  build; `sandbox-check` prints mixed numeric/non-numeric metrics and asserts
  the tolerant parser preserves both.

## Finished-execution detection, object-store completion, verdict on every path (2026-11-28, T69)

`fix/execution-terminal-detection` fixes the deploy after #172: the experiment
Job completed at 18:25:24 but the caller polled the Execution 115 more times and
reported `job_timeout` at 18:29:29.

- **v2 REST shape.** `_poll_execution` read `status.completionTime` (the
  v1/gcloud view). The Run Admin v2 Execution carries `completionTime`,
  `startTime`, `succeededCount`, `failedCount`, `cancelledCount`,
  `runningCount`, `conditions[].state` and `reconciling` at the **top level**.
  `is_execution_terminal` / `execution_succeeded` / `execution_condition_message`
  now flatten both shapes: completionTime; a `Completed`/`Succeeded` condition
  with `CONDITION_SUCCEEDED`/`CONDITION_FAILED`/`CONDITION_CANCELLED` (v2) or
  `status: "True"/"False"` (v1); or finished counts with `runningCount == 0`.
  An in-flight operation that omits `done` is detected by its `.../operations/`
  name.
- **Objects are the contract.** While polling, every few GETs `_poll_execution`
  also checks for `result.json` / `error.json` under the experiment prefix and
  returns a marked completion if either appeared, so a lagging control plane
  cannot turn a finished experiment into a timeout. `_collect` treats
  `result.json` with `exit_code == 0` as success.
- **Verdict on every exit path.** `agentic-kg sandbox-check` prints
  `SANDBOX_CHECK_VERDICT {...}` as the last stdout line for success, every
  failure category, skip and an unexpected exception (the exception is caught
  and reported). httpx/httpcore request logs are pinned to WARNING in the check
  and workflow worker. `deploy-master`/`gcp-diagnose` read the verdict they
  already grep for.
- **Job definition formatter.** A gcloud v1 **Job** nests the task template at
  `spec.template.spec.template.spec`; #172's fixture used the Execution shape
  (`spec.template.spec`), so tests passed and the real Job printed blank
  `image`/`serviceAccount`/`vpcAccess`. `scripts/format_run_job.py` now tries
  the v1 Job path first and falls back to a recursive task-template search.
  Recorded v2 Execution fixtures (`running`, `succeeded`, `failed`,
  `cancelled`) and operation fixtures drive the terminal tests.

## Experiment script visibility, fail-fast execution, Job diagnosis (2026-11-28, T68)

`fix/experiment-script-visibility` fixes the three defects #171's CI diagnosis
exposed on Deploy Master 46165148695 (the runner could not see the uploaded
script, the worker polled the run operation for 330 s after the execution
failed, and the Job-definition formatter printed blanks).

- **Runner reads GCS with visible errors.** `experiment_runner` now calls the
  GCS JSON API directly instead of `blob.exists()` (which maps every 404 to
  `False` and hides the body). 401 / 403 / 404 / 5xx are reported with status,
  body excerpt and the service-account email, e.g.
  `permission denied (403) reading gs://… as <sa>`. When the configured
  endpoint is a Private Google APIs VIP the request carries the canonical
  `Host: storage.googleapis.com`: the VIP is reached by address but routes on
  the API host, so `Host: private.googleapis.com` returns 404 for an object
  that exists. The worker also reads its own upload back before starting the
  Job, so a name mismatch fails at the worker.
- **`error.json`.** Every runner failure writes `{stage, category, message,
  status, body_excerpt, last_log}` beside the script. The backend/check read it
  and classify `download`/`exec`/`upload` as infrastructure; a non-zero script
  with `result.json` is still an experiment result.
- **Fail fast.** `POST :run` returns a long-running operation, not an
  Execution. `_poll_execution` now polls the operation's `done` (and its
  `error`/`response.name`), then the Execution's `completionTime`, and returns
  at the first terminal state with the Completed condition message. This is why
  the pre-fix deploy waited 330 s for an execution that failed in seconds.
- **Diagnosis formatter.** `scripts/format_run_job.py` renders image, command,
  args, timeout, maxRetries, serviceAccount, vpcAccess, resources and env
  **names** from either gcloud's v1 (`spec.template.spec`) or the v2
  (`template.template`) shape; `deploy-master` and `gcp-diagnose` use it, and a
  test runs it against a recorded JSON fixture. `build-images` parses services
  as exact comma tokens and prints the parsed set, so `if [ "false" = "true" ]`
  can no longer silently skip the experiment image.
- **IAM / cleanup reconciliation.** The experiment Job runs as
  `agentic-kg-experiment-${env}` with conditional `objectViewer` +
  `objectCreator` on `…/objects/<prefix>/`; the sandbox-check cleanup runs as
  the ingest Job's default compute identity, which can delete, so "deleted 2
  object(s)" does not contradict #170 (the *experiment* SA has no deleter).

## Sandbox endpoint is per runtime; deploy-time sandbox check (2026-11-28, T66)

`fix/sandbox-from-worker-job` fixes the staging run after #169 where the
evaluation experiment failed with `RetryError: ... private.googleapis.com ...
upload ... script.py`. The workflow step runs in the ingest Job, but #167 had
persisted the API service's `SandboxConfig` (including
`EXPERIMENT_GCS_ENDPOINT=https://private.googleapis.com`) into run metadata and
the worker reused it. The API and ingest Job share the application VPC
(`PRIVATE_RANGES_ONLY`) and the default compute service account, so the worker
does not lack IAM or a bucket/Job grant; it lacks a path to the *private* VIP,
which only the experiment Job's dedicated VPC + Private Google Access provides.

- **Endpoint resolved where the sandbox runs.** `sandbox_config_from_metadata`
  ignores `gcs_endpoint` (and the probe/timeout knobs) from metadata; the worker
  keeps its own env/default. `resolve_gcs_endpoint` probes the configured
  endpoint with a 5 s TCP connect and logs a fallback to
  `https://storage.googleapis.com`, which Cloud Run managed egress reaches. The
  API no longer persists `gcs_endpoint` in run metadata either.
- **Fail fast.** GCS reads/writes use `EXPERIMENT_GCS_REQUEST_TIMEOUT_SECONDS`
  (default 30) with client retries disabled, so a blocked path reports the real
  error instead of a 120 s `RetryError`. The experiment runner uses the same
  short timeout with its own private endpoint.
- **Deploy gate.** `agentic-kg sandbox-check` (routed from `job_runner`, run by
  `deploy-master` through the ingest Job's args override after `llm-check` and
  `workflow selfcheck`) uploads a tiny script, executes the experiment Job,
  polls, reads the result back and attempts cleanup. It reports `connectivity`,
  `permission`, `not_found`, `job_timeout` or `job_failed`. Cleanup is best
  effort: the runtime SA has no `storage.objects.delete`; the 30-day lifecycle
  rule covers leftovers.
- **Review gate text.** The `review_evaluation` recommendation is now the short
  `evaluation verdict <x>` (plus provenance abstention). The full limitation is
  kept out of the one-line header, stored up to 1000 chars and rendered wrapped
  under LIMITATIONS.

## Cross-process workflow state: durable store is the source of truth (2026-11-28, T65)

`fix/cross-process-workflow-state` fixes the staging split after #168: the list
showed `waiting_checkpoint` / `review_evaluation` while the detail page still
showed `current_step=approve_proposal`, no `evaluation_result`, messages ending
at the dispatch line and a frozen heartbeat. `DurableCheckpointSaver` subclasses
`InMemorySaver` and loaded a thread once, so the API kept serving the gate it
last saw while the Cloud Run Job advanced the durable checkpoint.

- **Revisioned checkpoints.** Each stored payload carries a monotonically
  increasing `revision` (and the node/row keeps it as a property). Before every
  `get_tuple`/`list`, `DurableCheckpointSaver` compares the stored revision and
  reloads a newer thread, discarding the stale in-memory copy. `get_state`,
  `get_status`, `list`, `apply_checkpoint_decision` and `advance_workflow` all go
  through that read.
- **Compare-and-set writes.** `save_thread` / `save_run` accept
  `expected_revision`; a stale writer gets `CheckpointConflictError` and the
  newer stored row is untouched. The saver adopts the newer copy before
  surfacing the conflict. Run-metadata writes replay only this process's delta
  onto a newer row rather than writing a whole stale copy.
- **Durable metadata is the base for reads.** Every mutation persists
  synchronously, so the stored row is never older than the local copy; the merge
  no longer lets the creating process mask the worker's heartbeat/status.
- **Server-side gate check.** A decision must name the gate currently pending in
  durable state. A stale gate (or a decision while a step is in flight) returns
  **409** with `requested_gate` and the actual `pending_gate`; the UI refetches
  and offers the right gate. `GateMismatchError` is also handled by the Research
  Loop router.
- **Detail evidence.** `GET /api/agents/workflows/{id}` returns `pending_gate`
  and `gate_recommendation` (ADR-0013 helper). `EvaluationResult` now carries the
  experiment `plan`, the actual generated script (`code_generated` used to hold
  stdout on failure), `execution_exit_code` and `execution_stderr`; the review
  gate renders plan/script/exit/stdout/stderr/metrics/recommendation, and the
  completed run renders a readable synthesis report.
- **Selfcheck deploy gate.** `workflow selfcheck` now builds a second saver over
  the same store, reads the run before the worker advances, and asserts the
  API-visible state matches the worker's new gate. (It cannot reach the API from
  the Job without a URL/token; the runner boundary is the same state.)
- **Tests.** Two savers over one store: A reads/decides, B advances, and A sees
  every step without a restart; stale-gate decisions raise `GateMismatchError`
  and return 409 through the API; store CAS rejects a stale write and keeps the
  newer state. The compiled-graph and API walks still reach synthesis.

## Async dispatch fallback, visible outcome, watchdog (2026-11-28, T64)

`fix/async-dispatch-fallback` fixes the regression after #167: a `select_problem`
approval was persisted but the run stayed at `waiting_checkpoint` with the old
gate, no error and no worker. Root causes the fix addresses:

- **Metadata shape.** #167 wrote the worker's execution settings at the top
  level of the run metadata, while `workflow_job` read them under `execution`,
  so the Job silently used Docker sandbox defaults. Both shapes are written
  now and both are read.
- **Dispatch outcome is evidence.** `CloudRunJobDispatcher.dispatch` returns a
  `DispatchOutcome` (dispatched / refused / failed, execution name, error).
  The runner persists `execution_mode`, `dispatch_result`, `job_execution`,
  `dispatch_error`, `dispatched_at` and `worker_started_at` on the run and
  appends a line to the activity log. The API list/detail responses expose
  those fields.
- **Dispatch is not a heartbeat.** A successful dispatch no longer writes
  `heartbeat_at`; the Job writes `worker_started_at` + heartbeat as its first
  action. A watchdog on read/list (`WORKFLOW_DISPATCH_WATCHDOG_SECONDS`,
  default 120) fails a run whose decision was applied but produced no worker,
  naming the dispatch result and execution. The existing 180 s lease still
  closes a worker that started and died.
- **No masking / no stale cache.** `get_state` presents the metadata's
  `running` while a step is in flight instead of the gate whose decision was
  written. Metadata reads merge the durable copy over the creating process's
  in-memory row for Job-owned runs, so the API sees the worker's heartbeat and
  a later decision cannot clobber it.
- **Self-check deploy gate.** `agentic-kg workflow selfcheck` (also
  `workflow_job`) creates a tagged run, runs ranking to `select_problem`,
  asserts candidates, and cancels it. `deploy-master` runs it through the
  ingest Job's args override (the `llm-check` mechanism), so a broken worker
  entrypoint/env fails the deploy without a browser.
- **Deploy leftovers.** The two untagged runs each deploy left at
  `select_problem` came from the core `test_start_workflow_returns_run_id` e2e
  and the API WebSocket e2e; both now send a `tag` and cancel in a `finally`.
- **Tests.** Permission-denied resume completes in-request; accepted-but-dead
  dispatch fails by name; a started worker reaches the next gate; two runners
  over one store share the Job heartbeat; and the real
  `python -m agentic_kg.job_runner workflow resume <id>` is driven as a
  subprocess over a file-backed store (catches arg/entrypoint errors).

## Asynchronous workflow steps + LLM timeouts + reviewable sandbox failures (2026-11-28, T63)

`feat/async-workflow-steps` fixes the staging run that passed ranking and all
three early gates but failed evaluation with `OpenAI extraction failed: Request
timed out`. Evaluation (code generation + Cloud Run Job sandbox) ran inside the
HTTP gate request; the request deadline was shorter than the real call.

- **Async gate resumption.** `WorkflowRunner` now separates
  `create_workflow` / `apply_checkpoint_decision` from `advance_workflow`. The
  API `POST /workflows` and both decision endpoints (Workflows detail and
  Research Loop) persist the decision, dispatch the continuation to a Cloud Run
  Job execution of the existing `job` image with an args override
  (`workflow resume <run_id>`), and answer **202** with the running row. When
  the Job cannot be started (no coordinates, or the API SA lacks
  `roles/run.jobsExecutorWithOverrides` on the Job) the runner logs the missing
  grant and falls back to the historical in-request path, so nothing regresses.
  The Job reads the durable checkpoint + run metadata in Neo4j; settings the
  ingest Job does not carry (`AGENT_GRAPH_SOURCE`, the experiment sandbox
  coordinates) are persisted in run metadata, so no Terraform change is needed.
- **Liveness.** Run metadata carries `heartbeat_at`/`lease_until`. The worker
  extends the lease every 15 s (default lease 180 s); the API closes an expired
  lease as `failed` on read/list/startup instead of hanging. The sandbox call
  now runs in a thread, so a blocking Cloud Run poll cannot freeze the
  heartbeat. The worker refreshes the owning research cycle (`sync_cycle_run`),
  so a newly reached gate appears without waiting for the next scheduled tick.
- **LLM timeouts as config.** `LLM_REQUEST_TIMEOUT_SECONDS` (default 180 s) with
  per-call-site floors (`evaluation.code_generation` 600 s), explicit per-call
  timeout/effort, one timeout retry with backoff, and `LLMTimeoutError` naming
  call site, timeout and budget. The instructor `JSON_SCHEMA`
  `create_with_completion` path has no stable streaming variant that preserves
  usage/finish_reason, so this PR relies on the bounded timeout + heartbeat
  rather than streaming. Code generation asks for a compact plan + <=120-line
  script under ADR-0009 constraints (no network/secrets/subprocesses; stdlib +
  numpy/scipy/scikit-learn/pandas; 5-minute budget) at `reasoning_effort="low"`.
- **Sandbox failures stay reviewable.** Script non-zero, sandbox timeout and a
  backend that cannot start all become a failed `EvaluationResult` at
  `review_evaluation`; the compiled-graph and API e2e tests pin all three.
- **llm-check** gains a code-generation probe at the real budget/effort/timeout.
- **Deploy test cleanup.** The post-deploy Playwright workflow tags its runs and
  cancels them in a `finally`, and sweeps only its own tagged leftovers, so
  deploys stop leaving workflows at `select_problem`.

## Bound identifiers + adversarial e2e + readable gates (2026-11-28, T62)

`fix/bind-ids-and-gate-ui` fixes the first staging run that passed ranking and
the first two gates but failed evaluation with `Problem not found:
llm-hallucination-knowledge-graphs`. The continuation model wrote its own slug
into `proposal.problem_id`, and evaluation looked the problem up by it.

- **Ids are bound in code.** Continuation always overwrites `problem_id` with
  `state.selected_problem_id` (logging a mismatch); evaluation and synthesis do
  the same before loading context, and synthesis binds `source_problem_id` to
  the selected problem. Legacy relation endpoints the graph does not know are
  dropped instead of written; canonical status updates use the selected id, not
  the model's. Ranking already validates batch ids against the candidate set.
- **Adversarial e2e.** The compiled-graph and API walks make the fake transport
  return an invented `problem_id` (plus an invented ranking id with a perfect
  score, invented synthesis endpoints, extra fields and long text). The walk to
  synthesis still passes; the invented ranking id is ignored and the proposal
  and evaluation carry the selected id.
- **Sandbox failures are reviewable.** A backend that cannot start, or a script
  that fails/times out, becomes a failed `EvaluationResult` at
  `review_evaluation`, not a failed run. Cloud Run Job polling waits 30 s past
  the per-run budget so the platform's own timeout is observed.
- **UI.** The Select Problem gate shows the statement and domain with score and
  rationale secondary; Approve Proposal renders title/methodology/outcome/
  steps/metrics/confidence with collapsible raw JSON. `WorkflowSummary` now
  carries `total_steps`/`completed_steps`, and the list computes them from the
  checkpoint state instead of leaving the default zero.
- **Staging provenance.** `AGENT_GRAPH_SOURCE` (Terraform
  `agent_graph_source`) still selects `legacy` on staging, which is why the
  proposal envelope abstains. The canonical path needs the `migration` extra
  (the API image has it) and a populated `:Canon__Problem` read model; the
  nightly ingest is still `legacy`, so flipping the setting is not yet safe.
  Terraform changes after the 2026-11-10 apply (the `LLM_*` surface) need one
  apply to be present on the staging services; code defaults match them.

## Workflow routing + compiled-graph e2e + durable run metadata (2026-11-27, T61)

`fix/workflow-routing-e2e` fixes the staging-only `KeyError: 'continue'` after
#164: the conditional edge after `ranking` mapped `"select_problem"` while
`_should_continue_after_agent` returns `"continue"`. Every router now declares
its possible returns as a `Literal`, `workflow_edges()` is the single source of
the path maps, and `_checked_path_map` validates each map at graph-build time;
a test asserts every declared return is a key and that a missing key raises.

The gap the five staging failures exposed was tests mocking the wrong layer.
`packages/core/tests/agents/test_workflow_e2e.py` now walks the compiled
production graph through the real `WorkflowRunner`, real agents and real
`OpenAIClient`/instructor (only the HTTP transport faked), a fake `GraphPort`
with 20 candidates and a fake sandbox, over
`DurableCheckpointSaver(InMemoryCheckpointStore)`. It asserts each gate's
status/current_step, provenance envelopes, ADR-0013 gate-agreement records
(through a real `ResearchCycleService`), a restart between gates, and a clean
rejection at each gate. `packages/api/tests/test_workflow_e2e.py` mirrors the
walk through TestClient using the Workflows-page and Research-Loop payloads.

Two further defects the tests exposed: gate stops presented the previous agent
as `current_step` and `running` (now the pending gate and
`waiting_checkpoint`), and a rejected gate left the run `running` (now a
terminal `rejected`). Run metadata was process-memory only, so deploy/scale-out
emptied the list and split a gate decision from the run; it is now persisted on
`:Canon__AgentRun` beside the checkpoints and listed/resumed by a fresh runner.

## Reasoning-aware token budgets + batched ranking (2026-11-27, T60)

`fix/llm-token-budgets` fixes the staging ranking failure after #163:
`finish_reason="length"` ("output is incomplete due to a max_tokens length
limit") because reasoning tokens count against the old output-sized 4096 budget.
`agentic_kg.llm_config` now owns the completion budget:
`LLM_MAX_OUTPUT_TOKENS` (default 16384, ceiling 32768) with per-call overrides
(evaluation code 24576; others max(env, override)); `LLM_RANKING_BATCH_SIZE`
(default 8). Terraform sets `LLM_MAX_OUTPUT_TOKENS` next to `LLM_MODEL` for the
API and every LLM Job. Agents pass their budget per call (the clients are
shared), so the previously unused `AgentLLMConfig.max_tokens` is now live.

Ranking scores candidates in bounded batches with a compact `(id, score, short
rationale)` schema (`RankingBatchResult`), merges by id, sorts by score, and
ignores ids outside the batch. Any call that hits the length limit retries once
at `min(2×budget, ceiling)` and then raises `LLMTruncationError` naming the call
site, budget and reasoning effort. Token usage (input, reasoning, output) is
logged per call and recorded in `ResearchState.llm_usage`; there is still no
per-call USD hook in the cycle, which keeps the documented estimate. `agentic-kg
llm-check` adds a ranking-batch probe so deploy/nightly fail on truncation.

The larger budget exposed an over-reservation in the SM-6 throttle: reserving
the full 16384 made a 30k-TPM smoke run wait ~34 s per ~2k-token call and hit
the 30-minute job limit. The throttle now reserves at most
`OPENAI_TPM_RESERVE_TOKENS` (default 4096) before a call and charges the
provider-reported total above that reserve after the call. That is a pacing
fix, not a threshold change: actual usage is still accounted for.

Tests: budget/batch precedence (`tests/test_llm_config.py`), batch/merge
(`tests/agents/test_ranking.py`), truncation retry over a fake HTTP transport
(`tests/extraction/test_openai_request_shape.py`), llm-check probe
(`tests/extraction/test_llm_check.py`). A session-autouse fixture pins the TPM
bucket high and resets it per test so unit tests do not sleep on the real clock.

## Configurable LLM models + failed workflow state (2026-11-27, T57)

Staging failed every LLM call because extraction defaulted to a retired model.
`fix/llm-model-config` puts model choice in one surface:
`LLM_PROVIDER` / `LLM_MODEL` / `EMBEDDING_MODEL`, resolved by
`agentic_kg.llm_config` and set explicitly in Terraform for the API and every
LLM-calling Job (`gpt-6.2-sol`, `claude-sonnet-5-5`, `text-embedding-3-small`;
the embedding model keeps the 1536-dimension index). `agentic-kg llm-check`
makes one tiny real structured call per model; deploy-master runs it after a
deploy and the nightly Job runs it before ingest, so a retired model fails the
deploy/run with the provider's message. Agent-node failures now set
`status=failed` in state, the graph routes a failed node to `END`, the runner
records the failing step and error, the API/list/detail show Failed with the
message, and startup closes `running` runs that have no resumable checkpoint.
Tests: `tests/test_llm_config.py` (precedence + retired-id denylist),
`tests/agents/test_runner.py`, `test_workflow.py`, `tests/pipeline/test_nightly.py`.

## Gate agreement evidence (2026-11-27, T55)

`feat/gate-agreement-evidence` supplies the evidence ADR-0011 left open and
records it in ADR-0013:

- **Before the decision.** Each pending gate stores an `AgentRecommendation` on
  its `:Canon__ResearchCycle` workflow entry: `select_problem` = top problem id +
  score margin; `approve_proposal` = approve/reject + rationale + confidence;
  `review_evaluation` = write/do-not-write + rationale + confidence + whether
  provenance abstained. The `GateDecision` records cycle/workflow id, policy
  version, recommendation, human decision, `decided_by`, `agreed` and the
  human's free-text reason on disagreement.
- **Statistic.** `GET /api/research/agreement?gate=&since=` and the Research
  Loop **Gate agreement** panel report per-gate comparable decisions (both a
  recommendation and a human decision; auto decisions excluded), agreed, rate,
  Wilson 95% lower bound and the last N disagreements. `agentic-kg autonomy
  status` is the read-only CLI view.
- **Promotion.** The policy schema gains per-gate
  `promotion.{min_decisions,min_agreement_lower_bound}` and
  `mode: auto_when_confident`. The system only reports `promotion_met`;
  promotion is a human PR to the versioned file. At runtime a non-human gate is
  refused while criteria are absent/unmet, and `review_evaluation` auto also
  needs a non-abstaining provenance envelope. The shipped file keeps every gate
  `human` and the pin test now also asserts promotion criteria exist.
- **Tests/docs.** `tests/agents/test_gate_agreement.py`,
  `test_autonomy_cli.py`, extended cycle/API tests; runbook and feature AC-10/11;
  ADR-0013.

## Staging UI blockers fix (2026-11-12, T51)

`fix/staging-ui-blockers` fixes the four backend blockers from the 2026-11-11
staging UI test:

- **Agent workflows:** `BaseLLMClient` now implements the agents'
  `structured_extract(response_model=, system_prompt=, user_prompt=)` shape as a
  delegate to the real `extract()`. Evaluation generates its script through
  `GeneratedCode` instead of the non-existent keyword args. A real
  `OpenAIClient`/`AnthropicClient` test mocks only the instructor client, so a
  missing method fails CI.
- **Extract From Text:** `process_text` wrote a private `_full_text` that
  `ExtractedText.full_text` ignored, so the segmenter saw an empty document and
  returned 0 problems in ~0.1 ms. Text now travels as `ExtractedText.raw_text`;
  per-section provider failures are recorded and a total failure becomes a 502
  from `/api/extract`, never an empty success.
- **Search:** vector search silently returned `[]` when the query embedding or
  node embeddings were absent. `hybrid_search` now falls back to a Cypher
  keyword match (`match_type="keyword"`), vector/index errors degrade instead of
  500ing, and `agentic-kg backfill-embeddings` (dry-run/limit/JSON) fills missing
  `ProblemConcept`/`Problem` vectors. Runbook:
  `docs/operations/embedding-backfill.md`. The Problems UI debounces search
  input by ~300 ms.
- **Signed-in identity:** the UI proxy forwards the IAP JWT under both
  `x-goog-iap-jwt-assertion` and the `x-iap-jwt-assertion` transport alias; the
  API verifies either signature. Failures log the reason plus the token's
  `aud`/`iss` (never the token), and `IAP_AUDIENCE_ALIASES` is an explicit
  comma-separated allowlist for a token whose `aud` differs from the documented
  Cloud Run format.
- **Research Loop 500:** `ResearchCycleService` loaded
  `config/research-autonomy.yaml` eagerly, but the API image did not copy
  `config/`; both GET endpoints raised `FileNotFoundError`. Policy loading is
  lazy now and `Dockerfile.api` copies `config/`. Research, Review and Runs pages
  show an error state for non-2xx instead of an empty state.

## IAP enablement fix (2026-11-10, T50)

The first `app_iap_enabled = true` apply (run 42650826106) failed because Cloud
Run API v2 rejects the `run.googleapis.com/iap-enabled` system annotation.
Terraform now sets `iap_enabled = true` on `google_cloud_run_v2_service.ui`
(provider google-beta, `launch_stage = "BETA"` while IAP is on) and grants
`roles/iap.httpsResourceAccessor` with the per-service
`google_iap_web_cloud_run_service_iam_member` instead of the project-level
binding. The provider pin moved from google-beta `~> 5.0` to `~> 6.31`
(`iap_enabled` in 6.30, per-service IAP IAM in 6.31). The UI service is updated
in place; the only destroys are the two old project-level IAM member bindings
replaced by narrower per-service ones. Detail: ADR-0012 and
`docs/operations/adding-a-tester.md`.

## Staging Google sign-in (2026-11-03, T47)

`feat/staging-sign-in` (ADR-0012) puts IAP directly on the UI Cloud Run service
and makes the API private. The browser talks only to the UI; a Next.js route
handler proxies `/api/*` and `/health` to the API with the user's
`x-goog-iap-jwt-assertion` and the UI service account's metadata ID token. The
API's `current_user` dependency verifies the IAP JWT (ES256, IAP public keys
cached, audience from `IAP_AUDIENCE`) and records the verified email as
`decided_by`; `AUTH_MODE=dev` is the local-only `X-User-ID` fallback. Terraform
owns `app_iap_enabled` (staging true), `app_allowed_members` (default
`user:djjay@vt.edu`), the UI service's `iap_enabled` field, the per-service
`roles/iap.httpsResourceAccessor` grants, and the API invoker bindings for the
UI SA, check Job and CI. Machine callers mint Cloud Run ID tokens; the API-key
gate is unchanged. With `feat/research-loop` now on master, the research-gates
router uses the same `current_user` dependency, so a gate decision records the
verified email too. Runbook: `docs/operations/adding-a-tester.md`.

## Research-progression loop (2026-10-26, T45)

`feat/research-loop` closes the loop from the proposal §IV-E / §V-G5. One
scheduled tick (`python -m agentic_kg.pipeline.cycle`) reconciles workflows that
already finished, re-ranks, starts up to `RESEARCH_CYCLE_TOP_K` (default 3)
workflows and runs each to its next human gate. Cycles are durable
`:Canon__ResearchCycle` nodes (app namespace, ADR-0004/0005) recording the
budget, selected problems, per-workflow ids/states, every gate decision
(who/when/note/edit) and the outcome. Each cycle also writes the shared
`PipelineRun` shape with `trigger="research_cycle"` (JSON under
`research-cycles/`), so the Runs page and the existing
`pipeline_run_completed`/`failed` log events cover it.

- **One graph view.** Ranking and the later agents read through the merged
  `GraphPort` (ADR-0010), selected by `AGENT_GRAPH_SOURCE`; the cycle Job gets
  the same Terraform value as the API. On the canonical source synthesis writes
  nothing directly — proposals become pending `:Canon__ReviewItem`s, as in a
  non-cycle workflow.
- **Durable gates.** `DurableCheckpointSaver` persists LangGraph checkpoints in
  `:Canon__AgentCheckpoint` nodes, so the API (or a later cycle Job) can resume
  a gate started by a different process days earlier. The API now builds its
  runner with it. Offline test: a tiny graph interrupted in one saver resumes
  in a fresh saver over the same store.
- **Autonomy is policy.** `config/research-autonomy.yaml` (v1) ships every gate
  `human`; a test pins it. `AutonomyPolicy` fails closed (`auto_if` needs a
  threshold; unknown/missing gates raise). ADR-0011 records the options and the
  evidence (P2 adviser/human agreement, shadow period, false-approval bound)
  required before the owner may enable auto. `auto`/`auto_if` are wired into the
  cycle's advance loop but not enabled.
- **Gates.** `GET/POST /api/research/...` and a new Research Loop page list
  pending gates and record approve/reject/edit-with-note. Only an approval can
  reach synthesis; rejection resumes the graph only to close it. `X-User-ID`
  required; decision recorded on the cycle before resume.
- **Budgets / kill switch.** `RESEARCH_CYCLE_ENABLED` (Terraform
  `research_cycle_enabled`) defaults **false**. Per-cycle USD cap, experiment
  cap and wall-time cap set `budget.stopped_by_budget` and a note. A stale
  `running` cycle is closed at the wall cap; a cycle waiting at a gate is
  `awaiting_gate` and does not block the next tick.
- **Infra.** `agentic-kg-research-cycle-<env>` Cloud Run Job, a step after
  curate in the nightly Workflow, and an optional weekly Scheduler — all
  Terraform-gated. Runbook: `docs/operations/research-cycle-runbook.md`; spec:
  `llm/features/research-progression-loop.md`.

Honest limits: evaluation rides the ADR-0009 execution backend merged from the
base branch (Docker locally, Cloud Run Job in GCP); the cycle's USD number is a
documented per-workflow estimate, not billing.

## Research agents on the canonical graph (2026-10-26, T44)

`feat/agents-canonical-kgps` gives the ranking/continuation/evaluation/
synthesis agents a `GraphPort` (ADR-0010). `AGENT_GRAPH_SOURCE=legacy|canonical`
selects `LegacyGraphPort` (unchanged behaviour) or `CanonicalGraphPort`, which
reads `Canon__Problem` identities/assertions/evidence through
`migration/canonical_read.py` and holds no write surface. Terraform owns
`agent_graph_source` (default `legacy`) and injects it into the API.

On the canonical path SynthesisAgent writes nothing: every proposed problem,
refinement, relation or status change becomes a pending `:Canon__ReviewItem`
with `source=agent`, run id, agent name, model and prompt version; approval
re-enters `commit_candidate` -> KGCS. Status changes are queued
`committable=false` (no KGCS operation). Every agent output carries an
`AgentProvenance` (KGPS `ProvenanceEnvelope` shape) with canonical assertion/
evidence ids, an honest abstain on legacy, and `derived_from` upstream output
ids. Outputs live in the runner's in-memory `AgentOutputStore`; `GET
/api/agents/outputs/{id}/provenance` returns the envelope plus KGPS `explain`
payloads. Durable output storage is a follow-up. Canonical ranking blends a documented graph-native score (evidence,
data availability, connectivity, freshness). Runbook:
`docs/operations/agents-canonical-runbook.md`.

## P2 nightly review queue (2026-10-26)

`feat/review-queue-p2` adds the adviser/human loop on top of P1 (#127, now
merged, so this branch is based directly on master). The new Cloud Run Job
`agentic-kg-adviser-<env>` runs `python -m agentic_kg.pipeline.curate` after the
nightly ingest in the same Workflow, reads the run's KGIS ledger, re-runs the
deterministic policy, and grades deferred candidates with a bounded KGCS
`StructuredAdviser` wired to the ledger's evidence registry (evidence **text**,
not ids). It writes `:Canon__ReviewItem` nodes in the canonical namespace
(idempotent on `(run_id, candidate_id)`); `GET/POST /api/review` and the
Review page decide them. Approval re-enters `run_curation` with the candidate
marked human-approved, so KGCS still plans and `PlanExecutor` still writes.
Rejections write nothing canonical. Both append a `:Canon__ReviewDecision`.
Only entity candidates and assertions with identity endpoints are queued;
artifacts and alias-endpoint assertions stay in `deferral_reasons`. The stage
reuses `NIGHTLY_MAX_LLM_USD` with a documented per-call estimate. It does not
change `nightly_ingest_mode` (staging is still `legacy`, so the queue is
honestly empty until the nightly opts into KGIS). Runbook:
`docs/operations/review-queue-runbook.md`.

## RQ1 extraction-reliability harness (2026-10-26, T43)

`agentic_kg.evaluation.rq1` measures precision/recall/F1 of extracted problems,
assumptions, constraints, datasets, metrics and baselines against versioned
`rq1-annotation/v1` JSONL annotations, overall and stratified by section, with
per-paper clustered bootstrap CIs, Cohen's kappa / Krippendorff's alpha, and
five error buckets. It is independent of `kg_eval` and runs on a default install
with no model call.

- Entry point: `python -m agentic_kg.evaluation.rq1 ...`; `make rq1-eval`;
  CI `.github/workflows/rq1-eval.yml` runs the frozen fixtures and uploads the
  JSON + Markdown report as an artifact.
- Annotation guide: `docs/evaluation/rq1-annotation-guide.md`. Converter:
  `agentic_kg.evaluation.annotations`, exposed as the `convert` subcommand.
- Frozen fixtures: `packages/core/tests/evaluation/fixtures/rq1/` (gold,
  predictions, corpus manifest). A regeneration test fails if they drift.
- **Honest coverage today:** the 8-paper corpus has annotations for 4 papers
  (`cskg`, `cskg2` reconciled; `empire`, `fact_completion` human) and only the
  `problem` field. The other four papers and five structured fields are reported
  as honest nulls, never `0.0` or false positives.
- **kg_eval bug:** the named `_unsupported_assertions` SUPPORTS-only bug is
  already fixed at the pinned agentic-kgis v0.6.0 (`285ca1d`; upstream #60/#62).
  No upstream PR was needed. The new
  `tests/migration/evaluation/test_kg_eval_grounding_support.py` pins the
  resolved dependency's `SUPPORTS` vs `DERIVED_FROM` semantics in the migration
  CI job.

## Enforced API-key auth + machine-only rotation (2026-10-21, R-3 PR-2)

`packages/api` now has `require_api_key` (`dependencies.py`), a router-level
dependency that constant-time compares `X-API-Key` with `API_KEY`. Missing and
wrong keys get the same 401; an empty key **or the public Terraform placeholder
seed** fails closed with 503 `auth not configured`. It is applied only to the
new `GET /api/auth/check` (router `routers/auth.py`); existing public endpoints
are unchanged and pinned by tests. PR-5 mounts `/api/query` and
`/api/provenance/*` behind the same dependency (spec
`llm/features/r3-answer-with-provenance.md` C5, AC-5/AC-6).

Rotation follows ADR-0007 rule 2, copying the Neo4j pattern:

- `agentic_kg.rotate_api_key_gcp` generates `secrets.token_urlsafe(48)` and
  adds an `API_KEY` version through the existing stdlib `SecretStore`
  (`rotate_password.py`); it refuses the placeholder and any degenerate key
  before writing, and logs only the version name.
- `agentic_kg.check_api_key` runs as the API identity, reads `API_KEY` from
  Secret Manager in-process, calls `/api/auth/check`, and prints only PASS/FAIL.
- Terraform: `API_KEY` container + placeholder seed (ABANDON/ignore_changes),
  API env `API_KEY:latest`, `api-key-rotator-<env>` SA with **only**
  `secretVersionAdder` on `API_KEY`, the rotate Job, and the check Job.
- `.github/workflows/rotate-api-key.yml`: monthly off-hour + dispatch, one
  non-cancelling concurrency group, pins both Jobs to the ingest image, rolls
  the API with a label stamp, runs the check, then disables superseded versions
  by basename. It never reads/adds a version or prints a value.
- Operator runbook: `docs/operations/api-key-rotation-runbook.md`.

## R-3 PR-1: contracts bump + canonical assertion lookups (2026-10-21, W5-1)

R-3's first slice (spec `llm/features/r3-answer-with-provenance.md`, C1+C2 /
AC-1+AC-2). The `[migration]` extra now pins agentic-kgis **v0.6.0**
(`285ca1d`, kg_contracts 2.3.0), agentic-kgcs **main** (`ac51b1a`, includes
#57's compatible-minor acceptance and the ADR-0027/0028 halves) and adds
**agentic-kgps v0.5.0** (`24a73c6`). The v2.0.0 kgcs tag would reject a 2.3.0
envelope, so it is not used. The ADR-0004 CI import check now imports `kgps`,
and `pin_gate.py` tracks all three SHAs.

Adapter changes forced by the bump: `RESTORE_IDENTITY` is applied (ADR-0027,
epoch-preserving, only from REVOKED); the RETRACT payload's `superseded_by`
transport is persisted on the retired record alongside `source_candidate_ids`
(ADR-0028); both canonical surfaces gain `get_assertion` (one uid index seek,
same visibility as `assertions_for`, subject-revoke shield included) and the
reader gains batched keyset `iter_assertions`; `capabilities()` declares
`supports_assertion_lookup`. Reconciled tripwires: contract suite now 28 named
tests; corpus candidate digest re-measured (`ea2d2dab…`) after verifying the
delta is additive-only; the evidence test pins the legacy locator fragment and
the new typed `Evidence.span` agreeing; Phase-5 reports regenerated (pin lines
only). New testcontainers coverage in
`tests/migration/neo4j/test_assertion_lookups.py` runs in CI.

Known limitations of the read surface (documented, not changed here):

- `superseded_by` is **not epoch-versioned**. A historical `include_superseded`
  read of an already-retired record shows the current pointer, not the pointer
  as it stood at that epoch (an ACTIVE historical view still clears it, because
  the contract forbids a pointer on an ACTIVE record).
- The ADR-0026 subject-revoke shield uses the identity's **latest** status.
  After `RESTORE_IDENTITY`, a historical read inside the revoked window is
  therefore no longer shielded; the shield is not time-travelled.

## Legacy Cloud Build triggers neutralised from the repo side (2026-10-09, T28)

Two **global** Cloud Build triggers created 2026-02-04
(`agentic-kg-api-staging`, `agentic-kg-ui-staging`, `cloudbuild.yaml`, running as
the default compute SA) were clobbering staging: they fire on pushes and ran
`gcloud run deploy`, which did a full `ReplaceService` and dropped the
Terraform-owned env flags (`CANONICAL_API_ENABLED`, `KGCS_CANONICAL_NAMESPACE`,
`GCP_*`), scaling and port. Audit log + revision creators confirm it (compute SA
`ReplaceService` beside every GitHub deploy). They are **not** in Terraform state
(`enable_build_triggers = false`) and the WIF CI SA has no Cloud Build permission,
so they cannot be disabled from CI — the owner deletes them by hand.

Repo-side neutralisation while they exist:

- `cloudbuild.yaml` is now explicitly **manual-only** (`deploy-master.yml` is the
  only automatic path). Every step begins with a trigger guard: if
  `$TRIGGER_NAME` is non-empty and `_ALLOW_TRIGGER_DEPLOY != "true"`, the step
  logs and exits 0, so a triggered build finishes SUCCESS in seconds without
  building, pushing or deploying. Cloud Build has no conditional steps, hence the
  guard in every step.
- Manual deploys now use `gcloud run services update --image --update-labels=commit=`
  (and `gcloud run jobs update` for the ingest Job), mirroring `deploy-master.yml`
  exactly — no `--set-env-vars`/`--set-secrets`/scaling/port flags, so a manual
  escape-hatch deploy also cannot drop Terraform-owned config (ADR-0006).
- Removed the redundant `images:` auto-push block: Cloud Build fails a build
  whose listed image was never created, which would have broken the guarded
  no-op path. The explicit guarded `docker push` steps already push sha/latest.
- Structural contract pinned by `packages/core/tests/test_cloudbuild_guard.py`
  (no `gcloud run deploy`; every step guarded; `_ALLOW_TRIGGER_DEPLOY` defaults
  to `"false"`). Operator procedure: `docs/operations/deploy-runbook.md`.

**Still open (owner action):** delete the two legacy triggers — Console → Cloud
Build → Triggers (region **global**) → Delete, or
`gcloud builds triggers delete agentic-kg-{api,ui}-staging --region=global`.
Do not touch the `denario-*` triggers.

## Label-OR problem lookups: investigated, no full scan (2026-10-09)

Follow-up to the #115 review. #115 label-scoped relation endpoints and the
synthesis provenance lineage with

`MATCH (n) WHERE n.id = $id AND (n:Problem OR n:ProblemConcept)`.

The review flagged this as a possible full scan — a label predicate in `WHERE`
is an expression, not a node pattern, so it *looks* like neither
`problem_id_unique` nor `problem_concept_id_unique` can be used. **Measured,
not assumed: it does not scan.** Against the suite's Neo4j 5.26
(testcontainers), `EXPLAIN` on the shipped queries plans as a `Union` of two
`NodeUniqueIndexSeek` operators — the planner splits the label disjunction and
uses each per-label unique id index. So `relations.create_relation`,
`repository.create_derived_from`, `repository.get_derived_from` need **no
rewrite**, and none was made. Pinned by a testcontainers test
(`tests/knowledge_graph/test_label_or_index_seek.py`, captures the real
queries and asserts no `AllNodesScan`/`NodeByLabelScan` and at least one index
seek) and a Docker-free plan-walker unit test. Note for future work: Neo4j
5.26 qualifies plan operators with `@<database>` (`NodeUniqueIndexSeek@neo4j`),
and write queries plan seeks with a lock (`NodeUniqueIndexSeek(Locking)`, as
CI showed for `create_relation` / `create_derived_from`); the walker strips both.

## Compat tripwires re-pointed after #115 (2026-10-09, #117)

Master's #114/#115 (synthesis write-back + agent provenance) repaired the
synthesis and continuation defects that the Phase-7 compatibility harness
(`packages/core/tests/migration/compat/`) had pinned as **scoped out** on the
integration line. The merge of master into integration (#117) therefore turned
five tripwires red; they are now re-pointed at the fixed code:

- `read_paths.py`: `agent.continuation.related_problems` moved
  `SCOPED_OUT` → `DECLARED_CHANGE` (its source endpoint is now label-scoped
  `:Problem OR :ProblemConcept`); `relations.create_relation.guard` and
  `repo.list_problems` snippets re-pointed at the #115 label-scoped /
  origin-filtered queries; new `agent.synthesis.derived_from_lineage` entry for
  `get_derived_from` (SCOPED_OUT — `DERIVED_FROM` is provenance, not a §4.4
  projected relation).
- `SCOPED_OUT_SURFACES` now holds one surface (`write.api.reviews`); the
  synthesis write-back and continuation related-problem read were retired.
- `probes.py` + `baseline/legacy_pre_llm_context.json`: a deterministic
  `continuation.related_problems` probe and its legacy baseline row.
- `test_scoped_out_write_surfaces.py`: the synthesis and continuation tripwires
  inverted into positive tests; the `/api/reviews/*` tripwire retained.

**Recorded gap, not hidden:** `get_related_problems` builds its relation
pattern from every `RelationType` member, so it also traverses `RELATED_TO`,
which §4.4 does not project; the read-path entry lists the four projected types
and names the `RELATED_TO` gap in its note (same shape as
`api.graph.problem_relations`' untyped pattern).

## Synthesis write-back + agent provenance (2026-10-08, #114)

`SynthesisAgent` had never written anything to the graph. It called
`repo.create_problem(id=, statement=, status=)` and
`relations.create_relation(source_id=, target_id=, relation_type="EXTENDS")`,
neither of which matches the real signature; both raised `TypeError`, which
the agent caught and logged at WARN. The unit tests `MagicMock`ed both methods
loosely, so CI stayed green. Fixed:

- writes a real `Problem` model; uses `RelationType.EXTENDS` / `RELATED_TO`
  (new enum member). The status write was also wrong
  (`update_problem(id, status=...)`) and now goes through the label-agnostic
  `repo.set_problem_status`.
- agent-derived problems are marked `origin="agent:synthesis"`, carry
  `workflow_run_id` and `trace_id`, hold a `derived_from` property shaped like
  `kg_contracts.Derivation {method, inputs[{kind, ref}], implementation_version}`,
  and get a `DERIVED_FROM` edge to each source problem. They can no longer be
  mistaken for extracted problems.
- relation endpoints resolve both `:Problem` and `:ProblemConcept` so
  synthesis can extend a canonical source.
- agent test mocks are now `create_autospec(Neo4jRepository/RelationService/
  SearchService)` — signature drift fails tests. New testcontainers
  integration test `tests/knowledge_graph/test_synthesis_writeback.py` proves
  the real Cypher writes provenance + lineage.
- API exposes `origin` on problem responses; UI shows an "agent-derived" badge.
- Review follow-up (PR #115): `get_related_problems` now traverses only
  `RelationType` members, so the synthesis `DERIVED_FROM` provenance edge no
  longer raises `ValueError` and bleeds the call for both source and derived;
  relation endpoints and `get_derived_from` are label-scoped
  (`:Problem OR :ProblemConcept`); `continuation.py` consumes the real
  `(Problem, ProblemRelation)` tuples instead of treating them as dicts;
  the problems list API takes an optional `origin` filter and the list/home
  views show the badge; `DERIVED_FROM` is deliberately a non-extraction edge,
  so a re-ingest of a source paper blocks unless `--force-rewrite` (pinned by
  a test).

Tracked under the KGPS provenance audit (djjay0131/agentic-kgps#1); the
`kg_contracts.Derivation` shape is the seam for the KGIS/KGCS adoption plan
(`llm/plans/2026-09-17-kgis-kgcs-adoption-migration.md`).

## Bounded-adviser adjudication + KGCS v2.0.0 re-pin (2026-10-05)

Phase-5 A3: the `new` arm is now **gradable**. The deterministic policy defers
the LLM extractor's `Method`/`Model`/`ResearchConcept` candidates to
`LLM_ASSESS` (`extraction_confidence=0.8 < auto_min_extraction=0.95`), so the
arm was an honest null. A new, OFF-by-default stage
(`MigrationConfig.use_kgcs_adjudication`, env `KGCS_ADJUDICATION_ENABLED`)
consults a bounded KGCS adviser over those candidates and folds the advice
through a declared deterministic gate; admitted candidates are planned by KGCS's
own `CurationPlanner` into one plan with the deterministic `Paper` identities.

- **Upstream gap, stated not worked around (adoption rule 7).** The brief
  proposed the `CurationOrchestrator`, but that adjudicates an ER *pair*, not a
  candidate admission, and KGCS v2.0.0 ships no adviser→promotion router. The
  gate is adopter-side and contributes a decision; the operation is KGCS's.
- **Laws held by test.** law 1 (failing/timeout/malformed adviser → plan
  byte-identical to flag-off), law 13 (a rejected candidate is never consulted,
  however loudly advice admits), law 16 (advisers return only
  `AdviserAssessment`; AST guard), replay determinism, flag-off identity.
- **SYNTHETIC recordings.** CI replays committed fixtures built by a scripted
  deterministic oracle (`scripts/record_admission_fixtures.py`), clearly labelled
  SYNTHETIC. They validate wiring, not model quality; the second report
  `docs/ground-truth/adoption-phase5-three-way-eval-adviser-synthetic.md` grades
  the arm and says so in its header. Live-model numbers await a staging run
  (`OpenAICompletionClient`). The deterministic-only report is unchanged.
- **Pins:** KGCS re-pinned to `e2c24fca` (tag v2.0.0), a metadata-only release
  over `727df56` (diff touches only CHANGELOG/memory-bank/pyproject version).

## Current State (2026-09-17)

**The CI smoke gate passes end to end for the first time.** `Smoke Test — Ingest`
had never once had a green run since it was added — not a regression, a gate
that never worked. Three independent defects, each hiding the next:

1. **`import fitz` printed a deprecation warning to stdout** (#52). The workflow
   redirects `agentic-kg ingest --json > ingest_result.json`, so the warning
   became line 1 and `json.load` died at char 0. **The six graph-shape
   assertions had never executed at all** — every prior fix attempt (SM-8b's
   taxonomy seeding, SM-8's B3-linker fix) was aimed at checks that were not
   running. Fixed by importing `pymupdf` (pin `>=1.24.3`).
2. **The topic assertion queried `BELONGS_TO` for Paper→Topic** (#52), which
   does not exist — that edge is `RESEARCHES`. Could never have passed.
3. **Retries bypassed the S2 rate limiter** (#56). `_make_request` acquired one
   token then handed the call to `retry_with_backoff(max_retries=3)`, so a
   single call could fire four requests back-to-back — a 4x overshoot of S2's
   1 RPS cumulative ceiling. The acquire now lives inside the retried function.

Plus a credential: `SEMANTIC_SCHOLAR_API_KEY` is set. Unauthenticated S2 draws
on a pool shared with every other anonymous caller, so `populate_citations`
failed for every paper and `CITES` landed 0 edges.

Assertion progress: **0 ever executed → 4/6 → 5/6 → 6/6**, `cites=19`.

**Governance is at agentic-governance v0.9.0** (#59–#64, 2026-09). Since the
v0.5 migration: canon location declared, `--layout` assertion added to CI, the
Plans slot declared (`llm/plans/`), and an artifact-routing rule installed in
`CLAUDE.md` + `AGENTS.md`. Control plane is `llm/`, data plane is `docs/`.

**Tests:** ~2207 passing (SEG-1 added +118).

### Open / in flight

- **#66 (open)** — `purge_paper_extraction` named relationships that do not
  exist in *both* topic-edge deletions: Paper→Topic matched `BELONGS_TO`
  (should be `RESEARCHES`) and ProblemConcept→Topic matched `HAS_TOPIC`, which
  is written nowhere in the codebase. Neither could ever match, so
  re-ingestion never purged topic edges and they accumulated one generation per
  run. The purge *is* live (`ingestion.py:572`), so this affected real data.
  Also repoints `.gcloudignore` at `llm/`.
- **#53 merged** (`d5d41fa`) — ground-truth Output B, paper 1 of 8. Victoria is
  continuing on the remaining 7.
- **Known-stale:** `techContext.md`'s setup block says `uv sync`, and a
  2026-09-07 note claims uv "was deliberately not adopted (SM-4)". Both are
  wrong as written — `uv` is installed and
  `uv run --with-editable ./packages/core --with pytest` runs the suite
  locally. Corrected in `techContext.md` on 2026-09-17.
- **No `.gitattributes`, `core.autocrlf` unset** — untouched files show as
  fully modified from CRLF/LF churn on Windows/WSL checkouts. Worth `* text=auto`.

### Carried follow-ups

- Promote `Governance Checks` to a *required* check (several green runs now).
- Triage the failing `cleanup-preview` GHA job.
- `deploy-pipeline-fix` PR-2 (Terraform lifecycle guardrail + AC-8 lint) and
  PR-3 (version pinning).
- Scrub the staging Neo4j browser endpoint from `docs/status/service-inventory`.
- If the nightly flakes on `CITES`, drop `SEMANTIC_SCHOLAR_RATE_LIMIT` to 0.9 —
  the circuit breaker still opened once even with correct pacing, so 1 RPS is
  tight for this workload.

<!-- docs-stats: authoritative source for the Pages status dashboard.
     Machine-read by .github/scripts/generate_site_data.py — removing or
     renaming this block fails `build-preview` with exit 2. Keep in sync
     with prose. -->
```yaml
# docs-stats
last_updated: 2026-09-17
# graph_* / problem_* were last measured against staging Neo4j on 2026-05-20
# and have NOT been re-measured since; the entity-expansion pipeline has run
# many times since, so treat them as a floor, not a current count.
graph_nodes: 282
graph_edges: 151
problem_mentions: 18
problem_concepts: 18
sanity_checks: "5/5 passing"
completed_sprints: 11
tests_passing: 2207
```

---

## SEG-1 VERIFIED (2026-09-07)

Spec → IMPLEMENTED, all 15 ACs met, **+118 tests** (2089 → 2207 passing; the 16 remaining failures are **pre-existing on clean `HEAD`** — verified by stashing — in `test_assert_deploy_parity`, `test_site_structure`, `test_smoke_assert`, `test_smoke_workflow_structure`, `test_pdf_extractor`, `test_pipeline`).

**Files created**
- `scripts/measure_segmentation.py` — per-paper before/after table vs `scripts/seg_baseline.json`, non-zero on regression, `--update-baseline` for the deliberate re-baseline. 100% covered.
- `scripts/seg_baseline.json` — post-SEG-1 chars + `(type, title)` sequence per paper.
- `packages/core/tests/test_measure_segmentation.py` (36 tests) — the comparison logic, PDF-free so it runs in CI.
- `packages/core/tests/extraction/fixtures/segmenter/ieee_roman_excerpt.txt` + `README.md` — 125 lines of **real** PyMuPDF output (running headers, ligatures, `A.`/`B.` subsections intact).

**Files modified**
- `extraction/section_segmenter.py` — `_ROMAN` + `_ENUMERATOR`; strip in `_classify_heading`; DEBUG-log rejected candidates in `_find_headings`; prefix group deleted from all 34 literals + the duplicate intro pattern. `segment_with_abstract` untouched (SEG-2's call).
- `ingestion.py` — `_found_section_types` / `_missing_wanted_sections` + one WARN in the per-paper loop.
- 3 test files, `docs/ground-truth/segmenter-findings.md`, `llm/features/BACKLOG.md`.

**Measured, reproduced against the corpus:** `fact_completion` 0 → **25,586**; `empire` 12,405 → **17,953** (gains `introduction` titled `I. INTRODUCTION`); six papers byte-identical *including* their section sequences. Verified honestly by baselining from `git show HEAD:...section_segmenter.py` first, then diffing the new code against it — not by asserting the spec's numbers.

**Decisions that changed during implementation**
1. **`_found_section_types` treats an empty-content section as not found** (Phase 5 review). Otherwise it disagrees with `_build_extractor_section_text`, and an empty `abstract` section would silence the AC-13 warning on a document contributing nothing.
2. **Fixed a latent bug in my own harness**: `path: Path = BASELINE_PATH` as a default arg binds at import, so a re-pointed `BASELINE_PATH` was silently ignored. It also caused a test run to overwrite the real baseline — caught by the two `committed_baseline` tests, which is precisely why they exist. Now resolved at call time.
3. **Corrected a misleading comment**: `count=1` is not what stops `II.B. Results`; the `^` anchor without `re.MULTILINE` already makes a second match unreachable.

**Tests are mutation-verified.** Re-introducing each rejected variant fails the suite: `[A-Z]` → 4 failures (incl. the document-level test that encodes the measured 13,137-char loss), hierarchical `4.4.` → 3, optional separator → 7.

**Coverage:** `section_segmenter.py` 97% — the 4 uncovered lines are `segment_with_abstract`'s dead `if abstract_match:` branch, i.e. the SEG-2 defect itself, deliberately left unexercised per AC-12. `ingestion.py` 99% (the 3 uncovered are the pre-existing `_paper_has_footprint` Cypher helper). `measure_segmentation.py` 100%. Ruff clean on `packages/core/src` and on every new file.

**Environment note:** the repo had **no working test venv** (`.venv` absent, `.venv-gt` has no pytest). Created `.venv` from pyenv 3.12.9 with `-e ./packages/core -e ".[dev]"`; it is gitignored. Note the Constellize implement skill's commands assume `uv run pytest` / `uv run crew`, neither of which exists here — `uv` was deliberately not adopted (SM-4) and the CLI is `agentic-kg`.

**Verify gates — all four PASS.**

| Gate | Result | Notes |
|------|--------|-------|
| 1. Test Integrity | PASS | 229 tests across the feature's suites; **100% line coverage** on `section_segmenter.py`, `ingestion.py` and `measure_segmentation.py` (542 stmts, 0 missed). |
| 2. Health Check | PASS | No bare excepts; narrow exception types deliberately let programming errors propagate (the SM-9 lesson) while data errors are reported per-paper; exit codes distinguish setup (2) from regression (1); `--update-baseline` refuses to bake an incomplete run. |
| 3. Deployment | PASS | Zero new dependencies; script is cwd-independent (verified by running it from `C:\`); no hardcoded secrets or absolute paths; `agentic-kg` entry point intact. |
| 4. Maintainability | PASS | Ruff clean on `packages/core/src` (the actual CI gate) and on every file this feature created or modified. Follows `smoke_assert.py`'s script shape and pragma convention. |

**Fixes applied during verification (3):**
1. Closed the last 4 uncovered lines — `segment_with_abstract`'s dead branch — with two tests instead of a pragma. They pin the SEG-2 defect exactly: the branch is reachable *only* when the abstract label sits at offset 0, which no real PDF satisfies. Useful input for SEG-2's fix-or-delete call.
2. Covered the pre-existing `_paper_has_footprint` helper (3 lines, untested anywhere before) to reach 100% on `ingestion.py`.
3. Gate 2 caught an unvalidated external input: a hand-edited baseline of the wrong shape raised a bare `AttributeError`. `_load_baseline` now validates and names the offending slugs.

**Pre-existing issues found but deliberately not fixed** (all verified present on clean `HEAD`):
- **16 suite failures + an `agentic-kg ingest --help` traceback are Windows-host problems in test/CLI code**, not product defects: cp1252 decode of em dashes (`cli.py:444` has `↔`; `test_smoke_workflow_structure` compares against a workflow name containing one), POSIX path assumptions (`'/path/to/paper.pdf'` vs `\path	o\paper.pdf`), and `bash` receiving an unconverted Windows path (9 of the 16, in `test_assert_deploy_parity`). All green on the Linux CI runner. **Worth a backlog item** — this is now the third distinct instance and it makes local development on Windows noisy.
- 25 ruff findings in `packages/api/src`, which no CI gate lints (`code-review.yml` / `deploy-*.yml` all lint `packages/core/src` only).

**Next:** spec **SEG-3** (run-in abstracts). Neither IEEE paper has an abstract yet, and neither has a methods section (SEG-5). **SEG-11 should be scheduled with SEG-5** — SEG-5's cheap fix (relax the method/experiment anchors) widens the phantom-heading surface.

---

## SEG-1 SPECIFIED (2026-09-06) — segmenter work begins

Branch `docs/ground-truth-cskg-reconciled`. Spec: `llm/features/seg1-roman-numeral-headings.md` (SPECIFIED, 15 ACs). First of the SEG-* segmenter defects to get a spec; **SEG-3 (run-in abstracts) is the agreed next one.**

**What the specification established by measurement**, not argument — the real `SectionSegmenter` was run against all 8 PDFs in `ground-truth-papers/` via `.venv-gt`, comparing four prefix variants:

| Paper | current | Roman + Arabic | Roman + `[A-Z]` |
|---|---:|---:|---:|
| `fact_completion` | 0 | **25,586** | 12,449 |
| `empire` | 12,405 | **17,953** | 17,953 |
| other 6 | — | byte-identical | byte-identical |

Four decisions, each with a number behind it:
1. **No `[A-Z]` prefix** — the backlog's own proposal. IEEE letters mark *subsections*, so `B. RESULTS AND DISCUSSION` (a child of `IV. EVALUATION`) gets promoted to top level, truncating `experiments` 3,045w → 1,032w and diverting the tail into a discarded type: **−13,137 chars**.
2. **Strip the enumerator in `_classify_heading`; delete the prefix group from all 34 literals.** One mechanism, so SEG-3/4/5 vocabulary inherits numbering. Blast radius covered by a new 14-row table-integrity test that also brings 4 previously untested section types (`background`, `discussion`, `acknowledgments`, `appendix`) under test.
3. **Flat enumerators only** — hierarchical `4.4.` stripping costs `hypothesis_generation` **5,585 chars** via the identical promote-the-child failure.
4. **Verification in 3 artifacts** — `scripts/measure_segmentation.py` + `seg_baseline.json` (local; `ground-truth-papers/` is gitignored at `.gitignore:75`, so no PDF test can run in CI), a ~150-line *real* PyMuPDF excerpt fixture with running headers and ligatures intact, and PDF-free unit tests. Baseline is JSON with `--update-baseline`, because SEG-3/4/5/7 will each legitimately move those numbers and a hand-edited guard gets commented out.

**Two findings that outlived the spec:**
- **The findings doc's "silent" framing is stale.** SM-1 moved `_build_extractor_section_text` ahead of `MIN_USABLE_CHARS` (`ingestion.py:291-296`), so `fact_completion` is logged `PDF source too thin: 0 chars`, counted `failed_thin`, and **skipped** (`:553-565`). The cost is a *dropped* paper worth 32 of 53 chain entities. What is still silent is the **partial** case — `cskg` clears the gate at 8,917 chars with no abstract and no methods and logs `INFO Full text acquired`. Spec AC-13 adds a WARN naming the missing types; AC-14 adds a DEBUG line per rejected heading candidate.
- **A new root cause, not among the findings doc's seven → SEG-11.** `_classify_heading("MODEL") == methods`: bare `model`/`method`/`approach`/`technique` patterns match single-word body and table lines. 5 phantom `methods` sections in `llm_ontology_gen` (a table column header), 4 in `kg_validation_hitl`, 2 in `kg_construction_survey`, 1 in `empire`. **This is why `empire` appeared to have a methods section at all** — its only `methods` block is a phantom `Method` line, so SEG-1's +5,548 is entirely intro/background and the paper still has no true methods section. Spec AC-15 files it as SEG-11 (not SEG-8 — taken) and notes the `SEG-n ↔ cause (n)` convention stops holding past (7).

**Next:** `/constellize-feature-implement seg1-roman-numeral-headings`, then spec SEG-3.

---
