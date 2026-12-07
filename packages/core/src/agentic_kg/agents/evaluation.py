"""
Evaluation Agent.

Assesses feasibility of continuation proposals and executes
evaluation code in a sandboxed Docker environment.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid

from agentic_kg.agents.base import BaseAgent
from agentic_kg.agents.config import SandboxConfig, get_agent_config
from agentic_kg.agents.experiment_broker import mint_run_token
from agentic_kg.agents.experiment_output import (
    ExperimentOutput,
    parse_experiment_output,
)
from agentic_kg.agents.experiment_tiers import (
    TIER_BROKER_MODELS,
    TIER_REAL_DATA,
    ExperimentTierRequest,
    default_models_for_tier,
    detect_availability,
    resolve_experiment_request,
    tier_label,
)
from agentic_kg.agents.prompts import (
    EVALUATION_CODE_PROMPT,
    EVALUATION_SYSTEM_PROMPT,
)
from agentic_kg.agents.provenance import build_provenance, record_agent_output
from agentic_kg.agents.sandbox import (
    ExecutionBackend,
    SandboxResult,
    classify_sandbox_error,
    create_execution_backend,
)
from agentic_kg.agents.schemas import (
    ContinuationProposal,
    EvaluationResult,
    ExecutionProvenance,
    ExperimentEvidence,
    ExperimentUsage,
    GeneratedCode,
    MetricResult,
    WorkflowStatus,
)
from agentic_kg.agents.state import ResearchState, add_error, add_message

logger = logging.getLogger(__name__)

#: The review gate shows limitations in full and wrapped. This is generous
#: enough for a whole infrastructure error (the old 200-char cut stopped mid
#: URL) while still bounding what is persisted on the run.
_LIMITATION_CHARS = 1000


def _limitation_excerpt(text: str) -> str:
    text = (text or "").strip()
    if len(text) <= _LIMITATION_CHARS:
        return text
    return text[:_LIMITATION_CHARS].rstrip() + "…"


def _string_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _manifest_versions() -> dict[str, str]:
    """Dataset name -> manifest version, for the evidence block."""
    from agentic_kg.agents.experiment_tiers import load_manifest

    manifest = load_manifest()
    return {
        str(name): str(entry.get("version") or "")
        for name, entry in manifest.items()
        if isinstance(entry, dict)
    }


def _failure_kind(result: SandboxResult) -> str:
    """Classify a failed sandbox run as infrastructure or experiment.

    ``backend == "unavailable"`` means the backend could not even be built
    (missing bucket/job config, auth, Docker daemon); a backend that marks the
    failure at dispatch/poll is infrastructure too. A script that ran and
    exited non-zero is an experiment failure: the science was tested.
    """
    if result.infrastructure_failure or result.backend == "unavailable":
        return "infrastructure"
    if not result.success:
        return "experiment"
    return ""


class EvaluationAgent(BaseAgent):
    """Evaluates continuation proposals via LLM analysis and sandboxed code execution."""

    def __init__(
        self,
        *args,
        sandbox: ExecutionBackend | None = None,
        sandbox_config: SandboxConfig | None = None,
        broker_client: object | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._sandbox = sandbox
        self._sandbox_config = sandbox_config or get_agent_config().sandbox
        #: Worker-side client that reads the broker's usage summary. Injected by
        #: tests (a direct BrokerService) or built as an HTTP client in prod.
        self._broker_client = broker_client
        self._active_experiment: dict | None = None

    @property
    def name(self) -> str:
        return "evaluation"

    @property
    def sandbox(self) -> ExecutionBackend:
        if self._sandbox is None:
            self._sandbox = create_execution_backend()
        return self._sandbox

    async def run(self, state: ResearchState) -> ResearchState:
        """
        Assess feasibility of the proposal, generate evaluation code,
        and run it in a sandboxed container.
        """
        self._log("Starting evaluation")
        state = {
            **state,
            "current_step": "evaluation",
            "status": WorkflowStatus.RUNNING.value,
        }

        proposal_data = state.get("proposal")
        if not proposal_data:
            state = add_message(state, self.name, "No proposal to evaluate")
            return add_error(state, "No proposal")

        try:
            proposal = ContinuationProposal.model_validate(proposal_data)
            # The selected problem is authoritative; never look up a context
            # by an id the model wrote into the proposal.
            problem_id = state.get("selected_problem_id") or proposal.problem_id
            if proposal.problem_id and proposal.problem_id != problem_id:
                logger.warning(
                    "Evaluation proposal carries problem_id %r; binding to the "
                    "selected problem %r",
                    proposal.problem_id,
                    problem_id,
                )
            proposal.problem_id = problem_id

            # Load problem context for code generation
            context = self.port.load_context(problem_id)

            # Resolve the approved experiment tier (ADR-0014). A requested tier
            # whose infrastructure is absent degrades to Tier 0 with a reason.
            experiment, resolved = self._prepare_experiment(state)
            self._active_experiment = experiment
            state = add_message(
                state,
                self.name,
                "Experiment tier: "
                f"{experiment['tier']} ({tier_label(experiment['tier'])})",
            )
            if resolved.degraded:
                state = add_message(state, self.name, resolved.degraded_reason)

            # Step 1: Generate evaluation code
            code, plan, state = await self._generate_code(
                proposal, context, state, experiment
            )
            state = add_message(state, self.name, f"Generated evaluation code ({len(code)} chars)")

            # Step 2: Execute in sandbox. Run it in a worker thread so the
            # workflow's heartbeat/lease keeps ticking while a Cloud Run Job is
            # polled; a blocking poll used to freeze the event loop for minutes.
            sandbox_result = await self._execute_code(code, experiment)
            state = add_message(
                state,
                self.name,
                f"Sandbox execution: {'success' if sandbox_result.success else 'failed'} "
                f"(exit code {sandbox_result.exit_code})",
            )

            # Step 3: Read the server-side usage/cost (authoritative) and
            # interpret. Nothing the script printed may crash the run: any
            # interpretation error becomes a reviewable ``interpretation``
            # failure at the review_evaluation gate.
            usage = self._fetch_usage(experiment)
            try:
                eval_result = await self._interpret_results(
                    proposal,
                    sandbox_result,
                    context,
                    code=code,
                    plan=plan,
                    experiment=experiment,
                    resolved=resolved,
                    usage=usage,
                )
                self._attach_provenance(
                    eval_result, proposal, context, state=state
                )
            except Exception as exc:  # noqa: BLE001 - surfaced at the gate
                logger.error("Could not interpret experiment output: %s", exc)
                eval_result = self._interpretation_failure(
                    proposal,
                    sandbox_result,
                    code=code,
                    plan=plan,
                    exc=exc,
                    experiment=experiment,
                    resolved=resolved,
                )
                state = add_message(
                    state,
                    self.name,
                    f"Interpretation failed: {type(exc).__name__}: {exc}",
                )
            state = add_message(state, self.name, f"Verdict: {eval_result.verdict}")

            return {
                **state,
                "evaluation_result": eval_result.model_dump(mode="json"),
                "evaluation_approved": False,
            }

        except Exception as e:
            logger.error(f"Evaluation failed: {e}")
            state = add_message(state, self.name, f"Error: {e}")
            return add_error(state, str(e))

    def _prepare_experiment(self, state: ResearchState):
        """Resolve the approved tier and mint a run token when it is real."""
        config = self._sandbox_config
        # Availability must reflect this runtime's effective configuration (the
        # SandboxConfig is env-derived in production, but tests and the CLI can
        # set fields directly).
        env = dict(os.environ)
        if config.broker_url:
            env["EXPERIMENT_BROKER_URL"] = config.broker_url
        if config.broker_token_secret:
            env["EXPERIMENT_BROKER_TOKEN_SECRET"] = config.broker_token_secret
        if config.allowed_models:
            env["EXPERIMENT_ALLOWED_MODELS"] = ",".join(config.allowed_models)
        if config.datasets_dir:
            env["EXPERIMENT_DATASETS_DIR"] = config.datasets_dir
        if config.datasets_manifest:
            env["EXPERIMENT_DATASETS_MANIFEST"] = config.datasets_manifest
        if config.datasets_bucket:
            env["EXPERIMENT_DATASETS_BUCKET"] = config.datasets_bucket
        availability = detect_availability(
            env, datasets_dir=config.datasets_dir or None
        )
        raw = state.get("experiment_config")
        if isinstance(raw, dict):
            requested = ExperimentTierRequest.from_mapping(
                raw, environ=env, source="gate"
            )
        else:
            tier = int(config.default_tier or 0)
            requested = ExperimentTierRequest(
                tier=tier,
                models=default_models_for_tier(tier, env) if tier else [],
                source="default",
            )
        resolved = resolve_experiment_request(requested, availability)
        effective = resolved.request
        tier = effective.tier
        models = list(effective.models) if tier >= TIER_BROKER_MODELS else []
        datasets = list(effective.datasets) if tier >= TIER_REAL_DATA else []
        caps = effective.caps()
        experiment: dict = {
            "tier": tier,
            "requested_tier": resolved.requested_tier,
            "models": models,
            "datasets": datasets,
            "budget_usd": effective.budget_usd,
            "caps": caps,
            "degraded": resolved.degraded,
            "degraded_reason": resolved.degraded_reason,
            "broker_url": config.broker_url if tier >= TIER_BROKER_MODELS else "",
            "broker_audience": config.broker_audience,
            "datasets_dir": config.datasets_dir,
            "datasets_manifest": config.datasets_manifest,
            "datasets_bucket": config.datasets_bucket,
            "datasets_prefix": config.datasets_prefix,
            "run_token": "",
            "experiment_id": uuid.uuid4().hex,
        }
        if tier >= TIER_BROKER_MODELS and config.broker_token_secret:
            run_id = str(state.get("run_id") or state.get("trace_id") or "")
            experiment["run_token"] = mint_run_token(
                run_id=run_id,
                experiment_id=experiment["experiment_id"],
                tier=tier,
                models=models,
                datasets=datasets,
                caps=caps,
                secret=config.broker_token_secret,
                ttl_seconds=config.run_token_ttl_seconds,
            )
        return experiment, resolved

    def _fetch_usage(self, experiment: dict) -> dict | None:
        """Read the broker's authoritative usage; None when Tier 0/unreachable."""
        if int(experiment.get("tier") or 0) < TIER_BROKER_MODELS:
            return None
        token = str(experiment.get("run_token") or "")
        if not token:
            return None
        try:
            if self._broker_client is not None:
                return dict(self._broker_client.usage(token))
            if not self._sandbox_config.broker_url:
                return None
            from agentic_kg.agents.experiment_broker import HttpBrokerClient

            client = HttpBrokerClient(
                base_url=self._sandbox_config.broker_url,
                audience=self._sandbox_config.broker_audience,
            )
            return client.usage(token)
        except Exception as exc:  # noqa: BLE001 - usage is evidence, not a crash
            logger.warning("Could not read broker usage for the run: %s", exc)
            return None

    def _interpretation_failure(
        self,
        proposal: ContinuationProposal,
        sandbox_result: SandboxResult,
        *,
        code: str,
        plan: str,
        exc: BaseException,
        experiment: dict | None = None,
        resolved: object | None = None,
    ) -> EvaluationResult:
        """A reviewable result for output the agent could not interpret.

        The experiment may have run, but the result is not trustworthy, so it
        is neither a scientific verdict nor an infrastructure failure. The raw
        stdout/stderr excerpt travels with it so a human can decide to retry or
        reject at the gate instead of the whole run turning ``failed``.
        """
        evidence = self._experiment_evidence(
            experiment=experiment,
            resolved=resolved,
            usage=None,
            artifacts=None,
            real=False,
        )
        provenance = ExecutionProvenance(
            backend=sandbox_result.backend,
            experiment_id=sandbox_result.experiment_id,
            result_uri=sandbox_result.result_uri,
            code_hash=sandbox_result.code_hash,
            image_digest=sandbox_result.image_digest,
            started_at=sandbox_result.started_at,
            finished_at=sandbox_result.finished_at,
            experiment=evidence,
        )
        return EvaluationResult(
            proposal_id=proposal.problem_id,
            feasibility_score=0.0,
            plan=plan,
            code_generated=code[:5000],
            execution_output=sandbox_result.stdout[:5000],
            execution_stderr=sandbox_result.stderr[:5000],
            execution_exit_code=sandbox_result.exit_code,
            execution_success=sandbox_result.success,
            failure_kind="interpretation",
            failure_category="interpretation",
            retryable=True,
            metrics_results=[],
            limitations=[
                "Could not interpret the experiment output: "
                f"{type(exc).__name__}: {_limitation_excerpt(str(exc))}",
                "The result is not trustworthy as a scientific verdict; "
                "retry evaluation or reject the proposal.",
            ],
            verdict="inconclusive",
            execution_provenance=provenance,
            experiment=evidence,
        )

    def _attach_provenance(self, eval_result, proposal, context, *, state) -> None:
        run_id = state.get("run_id") or ""
        trace_id = state.get("trace_id") or run_id
        upstream = [proposal.output_id] if proposal.output_id else []
        provenance = build_provenance(
            agent=self.name,
            run_id=run_id,
            trace_id=trace_id,
            source=self.source,
            assertion_ids=context.assertion_ids,
            assertion_evidence=context.assertion_evidence,
            evidence_ids=context.evidence_ids,
            derived_from=upstream,
            problem_ids=[proposal.problem_id],
            model=self.model,
            prompt_version=self.prompt_version,
            rationale=(
                f"{eval_result.verdict}: feasibility "
                f"{eval_result.feasibility_score:.2f}; execution "
                f"success={eval_result.execution_success}; "
                f"{eval_result.experiment.tier_label if eval_result.experiment else 'tier unknown'}"
            ),
            experiment=(
                eval_result.experiment.model_dump(mode="json")
                if eval_result.experiment is not None
                else None
            ),
        )
        payload = eval_result.model_dump(mode="json", exclude={"provenance"})
        eval_result.output_id = record_agent_output(
            self.output_store,
            agent=self.name,
            run_id=run_id,
            source=self.source,
            output_kind="evaluation_result",
            payload=payload,
            provenance=provenance,
            model=self.model,
            prompt_version=self.prompt_version,
        )
        eval_result.provenance = provenance

    async def _generate_code(
        self,
        proposal: ContinuationProposal,
        context,
        state,
        experiment: dict | None = None,
    ) -> tuple[str, str, ResearchState]:
        """Generate Python evaluation script via LLM.

        Returns ``(code, plan, state)``. The plan is the compact summary the
        generator wrote for a human reviewer; it is kept on the evaluation
        result so the review gate can show what the script intends.
        """
        steps_text = "\n".join(
            f"  {s.step_number}. {s.description}" for s in proposal.experimental_steps
        )
        datasets_text = "\n".join(f"  - {d.name}" for d in context.datasets) or "None specified"
        metrics_text = "\n".join(f"  - {m.name}" for m in context.metrics) or "None specified"

        user_prompt = EVALUATION_CODE_PROMPT.format(
            statement=context.statement,
            methodology=proposal.methodology,
            expected_outcome=proposal.expected_outcome,
            metrics=metrics_text,
            datasets=datasets_text,
            steps=steps_text or "None specified",
            tier_instructions=self._tier_instructions(experiment),
        )

        response = await self.llm.extract(
            prompt=user_prompt,
            response_model=GeneratedCode,
            system_prompt=EVALUATION_SYSTEM_PROMPT,
            max_tokens=self.max_tokens,
            call_site="evaluation.code_generation",
            # Code generation is long and largely mechanical; a lower effort
            # keeps the call inside the request timeout without reducing the
            # script's correctness. The per-call timeout is the longest one in
            # the pipeline (see llm_config.CALL_SITE_REQUEST_TIMEOUTS).
            reasoning_effort="low",
        )
        state = self._record_llm_usage(
            state, "evaluation.code_generation", response, budget=self.max_tokens
        )

        # Extract code block from response. Real clients return GeneratedCode;
        # test doubles still return a plain string.
        content = response.content
        code = content
        plan = ""
        if isinstance(content, GeneratedCode):
            code = content.code
            plan = content.plan.strip()
            if plan:
                state = add_message(state, self.name, f"Evaluation plan: {plan}")
        if isinstance(code, str):
            # Strip markdown code fences if present
            if "```python" in code:
                code = code.split("```python", 1)[1]
                code = code.split("```", 1)[0]
            elif "```" in code:
                code = code.split("```", 1)[1]
                code = code.split("```", 1)[0]
        return code.strip(), plan, state

    def _tier_instructions(self, experiment: dict | None) -> str:
        """The tier-specific paragraph appended to the code-generation prompt."""
        experiment = experiment or {}
        tier = int(experiment.get("tier") or 0)
        models = ", ".join(experiment.get("models") or []) or "none"
        datasets = ", ".join(experiment.get("datasets") or []) or "none"
        if tier <= 0:
            return (
                "GRANTED TIER: 0 (offline simulation only). There is no network "
                "and no real model or dataset is available. Simulate the "
                "methodology with the installed libraries and say plainly in "
                "`notes` that the result is a simulation, never that a real "
                "model or real data was measured."
            )
        if tier == 1:
            return (
                "GRANTED TIER: 1 (real models through the broker). You MAY call "
                "real chat/embedding models ONLY through the helper:\n"
                "    from experiment_io import llm\n"
                f"    llm.chat(model=M, messages=[...])   # allowed models: {models}\n"
                "    llm.embed(model=M, input=[...])\n"
                "    llm.usage()  # server-side token/cost summary\n"
                "You have no general network and no API key; the broker meters "
                "and caps every call. Do NOT invent, fabricate or download data: "
                "if no real dataset is granted, use only toy data and say so. "
                "Report what you actually called in `artifacts`, e.g. "
                "artifacts={'models_used': [...]}."
            )
        return (
            "GRANTED TIER: 2 (real models and real data). You MAY call real "
            "models through `experiment_io.llm` and load a curated dataset "
            "through:\n"
            "    from experiment_io import datasets\n"
            "    data = datasets.load(NAME)   # allowed datasets: "
            f"{datasets}\n"
            f"Allowed models: {models}\n"
            "You have no general network and no API key. Do NOT invent or "
            "fabricate data when a real dataset is granted; load it by name. "
            "Report what you actually used in `artifacts`, e.g. "
            "artifacts={'models_used': [...], 'datasets_used': [...]}. If you "
            "fall back to toy data, say so in `notes`."
        )

    async def _execute_code(
        self, code: str, experiment: dict | None = None
    ) -> SandboxResult:
        """Execute code in the configured sandbox.

        The backend's ``execute`` is synchronous (Docker wait, Cloud Run Job
        polling). Running it in a thread keeps the async workflow responsive:
        the run's heartbeat continues while a sandbox is waited on, so a slow
        experiment is not mistaken for a dead worker.

        A backend that cannot start (missing bucket/job configuration, GCS
        auth, Docker daemon) must still reach ``review_evaluation`` as a
        reviewable failed result instead of failing the whole run.
        """
        try:
            return await asyncio.to_thread(
                self.sandbox.execute, code, experiment=experiment
            )
        except TypeError:
            # An older/injected backend may not accept the ``experiment``
            # keyword; call it the historical way rather than fail the run.
            return await asyncio.to_thread(self.sandbox.execute, code)
        except Exception as exc:  # noqa: BLE001 - surfaced as a failed result
            logger.error("Sandbox execution could not start: %s", exc)
            return SandboxResult(
                success=False,
                stdout="",
                stderr=f"{type(exc).__name__}: {exc}",
                exit_code=-1,
                infrastructure_failure=True,
                failure_stage="start",
                failure_category=classify_sandbox_error(exc),
                backend="unavailable",
            )

    async def _interpret_results(
        self,
        proposal: ContinuationProposal,
        sandbox_result: SandboxResult,
        context,
        *,
        code: str = "",
        plan: str = "",
        experiment: dict | None = None,
        resolved: object | None = None,
        usage: dict | None = None,
    ) -> EvaluationResult:
        """Turn the sandbox output into a reviewable evaluation result.

        Parsing is tolerant (see :mod:`agentic_kg.agents.experiment_output`):
        non-numeric metric values are preserved as text observations, malformed
        JSON is noted, and no input raises. The whole call is additionally
        guarded by :meth:`run`, which turns any unexpected error into an
        ``interpretation`` failure at the gate.
        """
        output = parse_experiment_output(
            sandbox_result.stdout,
            sandbox_result.metrics,
            stderr=sandbox_result.stderr,
        )
        metrics_results = self._metric_results(output, context)

        # Determine verdict based on execution. An infrastructure failure is not
        # a scientific result: the experiment never ran, so it must not be
        # reported as ``not_viable``/0.10 (which reads as "the work failed").
        failure_kind = _failure_kind(sandbox_result)
        failure_category = str(sandbox_result.failure_category or "")
        if failure_kind == "infrastructure":
            verdict = "infrastructure_failed"
            feasibility = 0.0
        elif sandbox_result.timed_out:
            verdict = "not_viable"
            feasibility = 0.1
        elif not sandbox_result.success:
            verdict = "inconclusive"
            feasibility = 0.3
        elif metrics_results and any(r.improvement and r.improvement > 0 for r in metrics_results):
            verdict = "promising"
            feasibility = 0.8
        else:
            verdict = "inconclusive"
            feasibility = 0.5

        # The script may state its own verdict. Honour it only when the
        # experiment actually ran; a failed execution is never a scientific
        # "promising". An unrecognised label is a parse note, not a crash.
        if failure_kind == "" and not sandbox_result.timed_out and output.verdict:
            verdict = output.verdict

        evidence = self._experiment_evidence(
            experiment=experiment,
            resolved=resolved,
            usage=usage,
            artifacts=output.artifacts,
            real=(failure_kind == "" and not sandbox_result.timed_out),
            observations=output.observations,
        )
        # A simulation, or a real tier that produced no real call, can never be
        # stronger than "inconclusive" (ADR-0014).
        tier_note = ""
        if verdict == "promising" and not evidence.real_evidence:
            verdict = "inconclusive"
            feasibility = min(feasibility, 0.5)
            tier_note = (
                "Tier 0 is a simulation only; the verdict is capped at "
                "inconclusive."
                if evidence.tier == 0
                else "No real model/data call was observed; the verdict is "
                "capped at inconclusive."
            )

        limitations = []
        if failure_kind == "infrastructure":
            category = f" [{failure_category}]" if failure_category else ""
            limitations.append(
                "Experiment infrastructure failed"
                f"{category}: {_limitation_excerpt(sandbox_result.stderr)}"
            )
            limitations.append(
                "The experiment never ran, so the science was not tested; "
                "retry evaluation."
            )
        else:
            if sandbox_result.timed_out:
                limitations.append("Execution timed out")
            if not sandbox_result.success:
                limitations.append(
                    f"Execution error: {_limitation_excerpt(sandbox_result.stderr)}"
                )
        if not output.has_metrics:
            limitations.append("No structured metrics output produced")
        for note in output.parse_notes:
            limitations.append(f"Output parsing: {note}")
        if evidence.degraded_reason:
            limitations.append(evidence.degraded_reason)
        if tier_note:
            limitations.append(tier_note)
        if evidence.real_evidence:
            limitations.append(
                "This result is real evidence about the named models/data; "
                "anything outside them remains assumed (see the assumptions)."
            )
        elif evidence.tier >= TIER_BROKER_MODELS:
            limitations.append(
                "A real tier was granted but no real model/data call was "
                "observed; treat this as a simulation."
            )

        provenance = ExecutionProvenance(
            backend=sandbox_result.backend,
            experiment_id=sandbox_result.experiment_id,
            result_uri=sandbox_result.result_uri,
            code_hash=sandbox_result.code_hash,
            image_digest=sandbox_result.image_digest,
            started_at=sandbox_result.started_at,
            finished_at=sandbox_result.finished_at,
            experiment=evidence,
        )

        return EvaluationResult(
            proposal_id=proposal.problem_id,
            feasibility_score=feasibility,
            plan=plan,
            # The script the reviewer is approving, not the sandbox's output.
            code_generated=code[:5000],
            execution_output=sandbox_result.stdout[:5000],
            execution_stderr=sandbox_result.stderr[:5000],
            execution_exit_code=sandbox_result.exit_code,
            execution_success=sandbox_result.success,
            failure_kind=failure_kind,
            failure_category=failure_category,
            retryable=failure_kind == "infrastructure",
            metrics_results=metrics_results,
            observations=output.observations,
            parse_notes=output.parse_notes,
            limitations=limitations,
            verdict=verdict,
            execution_provenance=provenance,
            experiment=evidence,
        )

    def _experiment_evidence(
        self,
        *,
        experiment: dict | None,
        resolved: object | None,
        usage: dict | None,
        artifacts,
        real: bool,
        observations: list[str] | None = None,
    ) -> ExperimentEvidence:
        """Build the honest measured-vs-assumed block for the gate."""
        experiment = experiment or {}
        tier = int(experiment.get("tier") or 0)
        requested_tier = int(
            experiment.get("requested_tier")
            or getattr(resolved, "requested_tier", tier)
            or tier
        )
        degraded_reason = str(
            experiment.get("degraded_reason")
            or getattr(resolved, "degraded_reason", "")
            or ""
        )
        artifacts = artifacts if isinstance(artifacts, dict) else {}
        script_models = _string_list(artifacts.get("models_used"))
        script_datasets = _string_list(artifacts.get("datasets_used"))
        usage_models = _string_list((usage or {}).get("models"))
        models_used = list(dict.fromkeys([*script_models, *usage_models]))
        datasets_used = list(dict.fromkeys(script_datasets))

        requested_datasets = _string_list(experiment.get("datasets"))
        dataset_versions = {}
        if datasets_used:
            manifest = _manifest_versions()
            for name in datasets_used:
                if name in manifest:
                    dataset_versions[name] = manifest[name]

        model_evidence = bool((usage or {}).get("requests")) or bool(models_used)
        data_evidence = bool(datasets_used)
        real_evidence = bool(real) and tier >= TIER_BROKER_MODELS and (
            model_evidence and (tier < TIER_REAL_DATA or data_evidence)
        )

        measured_on: list[str] = []
        if real_evidence:
            if models_used:
                measured_on.append("models: " + ", ".join(models_used))
            if datasets_used:
                versions = [
                    f"{name}@{dataset_versions.get(name, 'version unknown')}"
                    for name in datasets_used
                ]
                measured_on.append("datasets: " + ", ".join(versions))

        assumed = [
            str(item) for item in (observations or []) if str(item).strip()
        ]
        if not real_evidence and tier == 0:
            assumed.append(
                "The whole experiment is a simulation; no real model or real "
                "dataset was measured."
            )
        elif not real_evidence:
            assumed.append(
                "No real model/data call was observed, so the result remains "
                "assumed rather than measured."
            )
        if tier >= TIER_REAL_DATA and not datasets_used:
            assumed.append(
                "No curated dataset was loaded; results about real data remain "
                "assumed."
            )
        if requested_datasets and not datasets_used:
            assumed.append(
                "Granted datasets were not used: " + ", ".join(requested_datasets)
            )

        usage_model = None
        if usage:
            caps = usage.get("caps") if isinstance(usage.get("caps"), dict) else {}
            usage_model = ExperimentUsage(
                requests=int(usage.get("requests") or 0),
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                embeddings=int(usage.get("embeddings") or 0),
                cost_usd=float(usage.get("cost_usd") or 0.0),
                models=usage_models,
                over_cap=bool(usage.get("over_cap")),
                caps=caps,
            )

        return ExperimentEvidence(
            tier=tier,
            tier_label=tier_label(tier),
            real_evidence=real_evidence,
            requested_tier=requested_tier,
            degraded_reason=degraded_reason,
            models_used=models_used,
            datasets_used=datasets_used,
            dataset_versions=dataset_versions,
            measured_on=measured_on,
            assumed=assumed,
            usage=usage_model,
        )

    @staticmethod
    def _metric_results(
        output: ExperimentOutput, context
    ) -> list[MetricResult]:
        """Build one ``MetricResult`` per numeric or text metric, never raising."""
        results: list[MetricResult] = []
        for name, value in output.metrics.items():
            baseline = EvaluationAgent._baseline_for(name, context)
            improvement = None
            if baseline is not None and baseline != 0:
                try:
                    improvement = (value - baseline) / abs(baseline)
                except (TypeError, ZeroDivisionError, OverflowError):
                    improvement = None
            results.append(
                MetricResult(
                    name=name,
                    value=value,
                    baseline_value=baseline,
                    improvement=improvement,
                )
            )
        for name, text in output.text_metrics.items():
            results.append(
                MetricResult(
                    name=name,
                    value=None,
                    baseline_value=EvaluationAgent._baseline_for(name, context),
                    notes=f"non-numeric value: {text}",
                )
            )
        return results

    @staticmethod
    def _baseline_for(name: str, context) -> float | None:
        for metric in getattr(context, "metrics", []) or []:
            if str(metric.name).lower() == str(name).lower():
                return metric.baseline_value
        return None
