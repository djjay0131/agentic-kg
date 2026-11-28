"""
Evaluation Agent.

Assesses feasibility of continuation proposals and executes
evaluation code in a sandboxed Docker environment.
"""

from __future__ import annotations

import asyncio
import logging

from agentic_kg.agents.base import BaseAgent
from agentic_kg.agents.experiment_output import (
    ExperimentOutput,
    parse_experiment_output,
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

    def __init__(self, *args, sandbox: ExecutionBackend | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._sandbox = sandbox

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

            # Step 1: Generate evaluation code
            code, plan, state = await self._generate_code(proposal, context, state)
            state = add_message(state, self.name, f"Generated evaluation code ({len(code)} chars)")

            # Step 2: Execute in sandbox. Run it in a worker thread so the
            # workflow's heartbeat/lease keeps ticking while a Cloud Run Job is
            # polled; a blocking poll used to freeze the event loop for minutes.
            sandbox_result = await self._execute_code(code)
            state = add_message(
                state,
                self.name,
                f"Sandbox execution: {'success' if sandbox_result.success else 'failed'} "
                f"(exit code {sandbox_result.exit_code})",
            )

            # Step 3: Interpret results. Nothing the script printed may crash
            # the run: any interpretation error becomes a reviewable
            # ``interpretation`` failure at the review_evaluation gate.
            try:
                eval_result = await self._interpret_results(
                    proposal,
                    sandbox_result,
                    context,
                    code=code,
                    plan=plan,
                )
                self._attach_provenance(
                    eval_result, proposal, context, state=state
                )
            except Exception as exc:  # noqa: BLE001 - surfaced at the gate
                logger.error("Could not interpret experiment output: %s", exc)
                eval_result = self._interpretation_failure(
                    proposal, sandbox_result, code=code, plan=plan, exc=exc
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

    def _interpretation_failure(
        self,
        proposal: ContinuationProposal,
        sandbox_result: SandboxResult,
        *,
        code: str,
        plan: str,
        exc: BaseException,
    ) -> EvaluationResult:
        """A reviewable result for output the agent could not interpret.

        The experiment may have run, but the result is not trustworthy, so it
        is neither a scientific verdict nor an infrastructure failure. The raw
        stdout/stderr excerpt travels with it so a human can decide to retry or
        reject at the gate instead of the whole run turning ``failed``.
        """
        provenance = ExecutionProvenance(
            backend=sandbox_result.backend,
            experiment_id=sandbox_result.experiment_id,
            result_uri=sandbox_result.result_uri,
            code_hash=sandbox_result.code_hash,
            image_digest=sandbox_result.image_digest,
            started_at=sandbox_result.started_at,
            finished_at=sandbox_result.finished_at,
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
                f"success={eval_result.execution_success}"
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
        self, proposal: ContinuationProposal, context, state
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

    async def _execute_code(self, code: str) -> SandboxResult:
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

        provenance = ExecutionProvenance(
            backend=sandbox_result.backend,
            experiment_id=sandbox_result.experiment_id,
            result_uri=sandbox_result.result_uri,
            code_hash=sandbox_result.code_hash,
            image_digest=sandbox_result.image_digest,
            started_at=sandbox_result.started_at,
            finished_at=sandbox_result.finished_at,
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
