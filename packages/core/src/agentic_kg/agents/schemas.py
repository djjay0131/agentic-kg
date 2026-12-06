"""
Agent output schemas.

Pydantic models for structured agent outputs. These models define the
expected structure for each agent's output and can be used with the
instructor library for structured LLM responses.
"""

import math
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from agentic_kg.agents.provenance import AgentProvenance


def _utc_now() -> datetime:
    """Get current UTC time."""
    return datetime.now(timezone.utc)


def _coerce_finite_float(value: Any) -> Optional[float]:
    """Best-effort finite float from a script/model-provided value.

    Booleans become ``0``/``1``, numeric strings are parsed, and ``NaN`` /
    ``Infinity`` / non-numeric text return ``None`` so the caller can route the
    original value to notes instead of raising a validation error.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _coerce_float_fields(
    data: Any,
    fields: tuple[str, ...],
    *,
    default: Optional[float] = None,
    clamp: Optional[tuple[float, Optional[float]]] = None,
) -> Any:
    """Coerce numeric-looking values for ``fields`` before pydantic validates.

    An unparseable value becomes ``default`` (or ``None`` for an optional
    field) rather than raising. Values are clamped to ``clamp`` when given, so
    a model that returns ``2.0`` for a 0-1 score cannot crash the graph.
    """
    if not isinstance(data, dict):
        return data
    result = dict(data)
    for field_name in fields:
        if field_name not in result:
            continue
        raw = result[field_name]
        if raw is None:
            continue
        number = _coerce_finite_float(raw)
        if number is None:
            result[field_name] = default
            continue
        if clamp is not None:
            low, high = clamp
            number = max(low, number)
            if high is not None:
                number = min(high, number)
        result[field_name] = number
    return result


# =============================================================================
# Enums
# =============================================================================


class CheckpointType(str, Enum):
    """Types of human-in-the-loop checkpoints."""

    SELECT_PROBLEM = "select_problem"
    APPROVE_PROPOSAL = "approve_proposal"
    REVIEW_EVALUATION = "review_evaluation"


class CheckpointDecision(str, Enum):
    """Human decisions at checkpoints."""

    APPROVE = "approve"
    REJECT = "reject"
    EDIT = "edit"


class WorkflowStatus(str, Enum):
    """Status of a research workflow."""

    PENDING = "pending"
    RUNNING = "running"
    WAITING_CHECKPOINT = "waiting_checkpoint"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    #: A human rejected a gate. The graph stops there and writes nothing; the
    #: terminal state is distinct from a cancellation and from a failure.
    REJECTED = "rejected"


# =============================================================================
# Ranking Agent Schemas
# =============================================================================


class RankedProblem(BaseModel):
    """A problem scored by the Ranking Agent."""

    problem_id: str = Field(..., description="ID of the problem in the KG")
    statement: str = Field(..., description="Problem statement for display")
    #: The candidate's topic/domain, copied from the graph row (not the model).
    domain: Optional[str] = Field(
        default=None, description="Topic or domain the problem belongs to"
    )
    score: float = Field(ge=0, le=1, description="Overall ranking score (0-1)")
    tractability: float = Field(
        ge=0, le=1, description="How feasible is this to work on (0-1)"
    )
    data_availability: float = Field(
        ge=0, le=1, description="Are datasets and baselines available (0-1)"
    )
    cross_domain_impact: float = Field(
        ge=0, le=1, description="Potential impact across research domains (0-1)"
    )
    rationale: str = Field(
        ..., min_length=10, description="Explanation of the ranking"
    )
    related_problem_count: int = Field(
        default=0, description="Number of related problems in the graph"
    )

    # Canonical graph-native features (ADR-0010). ``None`` on the legacy
    # source, where the historical LLM-only ranking is unchanged.
    graph_native_score: Optional[float] = Field(
        default=None, ge=0, le=1,
        description="Deterministic score from canonical graph features",
    )
    problem_age_days: Optional[float] = Field(
        default=None, ge=0, description="Age of the canonical problem record"
    )
    evidence_strength: Optional[float] = Field(
        default=None, ge=0, le=1,
        description="Share of assertions backed by evidence",
    )
    connectivity: Optional[float] = Field(
        default=None, ge=0, le=1,
        description="Normalised assertion/neighbour count",
    )
    dataset_count: int = Field(default=0, ge=0)
    metric_count: int = Field(default=0, ge=0)
    output_id: str = Field(
        default="", description="Agent output id for provenance lookup"
    )
    provenance: Optional[AgentProvenance] = Field(
        default=None, description="KGPS provenance envelope for this output"
    )

    @model_validator(mode="before")
    @classmethod
    def coerce_scores(cls, data: Any) -> Any:
        """Coerce a word in a score field instead of raising (LLM output)."""
        data = _coerce_float_fields(
            data,
            ("score", "tractability", "data_availability", "cross_domain_impact"),
            default=0.0,
        )
        data = _coerce_float_fields(
            data,
            ("graph_native_score", "evidence_strength", "connectivity"),
            default=None,
        )
        return _coerce_float_fields(data, ("problem_age_days",), default=None)


class RankingResult(BaseModel):
    """Output of the Ranking Agent."""

    ranked_problems: list[RankedProblem] = Field(
        default_factory=list, description="Problems sorted by score descending"
    )
    query_summary: str = Field(
        default="", description="Summary of the query/filters used"
    )
    total_candidates: int = Field(
        default=0, description="Total problems considered before filtering"
    )


class RankedProblemScore(BaseModel):
    """The compact per-candidate output of one bounded ranking batch.

    It deliberately omits the problem statement (the caller already has it) and
    the per-dimension scores: a batch response must stay small so the visible
    output does not grow with the candidate list. The caller expands each score
    back into a full :class:`RankedProblem` using the candidate it already
    holds.
    """

    problem_id: str = Field(..., description="ID of the problem from the batch")
    score: float = Field(ge=0, le=1, description="Overall ranking score (0-1)")
    rationale: str = Field(
        ..., min_length=10, description="One short sentence explaining the score"
    )

    @model_validator(mode="before")
    @classmethod
    def coerce_score(cls, data: Any) -> Any:
        return _coerce_float_fields(data, ("score",), default=0.0)


class RankingBatchResult(BaseModel):
    """Output of one bounded ranking batch: ids + scores + short rationales."""

    scores: list[RankedProblemScore] = Field(
        default_factory=list, description="Scores for the candidates in the batch"
    )


# =============================================================================
# Continuation Agent Schemas
# =============================================================================


class ExperimentalStep(BaseModel):
    """A concrete step in a research continuation proposal."""

    step_number: int = Field(ge=1, description="Order of the step")
    description: str = Field(
        ..., min_length=10, description="What to do in this step"
    )
    expected_output: str = Field(
        ..., description="What this step should produce"
    )
    tools_or_methods: list[str] = Field(
        default_factory=list, description="Tools or methods needed"
    )


class ContinuationProposal(BaseModel):
    """Output of the Continuation Agent."""

    problem_id: str = Field(..., description="ID of the source problem")
    title: str = Field(..., min_length=5, description="Short title for the proposal")
    methodology: str = Field(
        ..., min_length=20, description="Proposed methodology to extend/resolve the problem"
    )
    expected_outcome: str = Field(
        ..., min_length=10, description="What results are expected"
    )
    required_resources: list[str] = Field(
        default_factory=list,
        description="Compute, data, tools needed",
    )
    experimental_steps: list[ExperimentalStep] = Field(
        default_factory=list, description="Concrete steps to execute"
    )
    metrics_to_evaluate: list[str] = Field(
        default_factory=list, description="Metrics to measure success"
    )
    confidence: float = Field(
        ge=0, le=1, default=0.5, description="Agent confidence in this proposal"
    )
    rationale: str = Field(
        default="", description="Why this continuation was proposed"
    )
    output_id: str = Field(
        default="", description="Agent output id for provenance lookup"
    )
    provenance: Optional[AgentProvenance] = Field(
        default=None, description="KGPS provenance envelope for this proposal"
    )

    @model_validator(mode="before")
    @classmethod
    def coerce_confidence(cls, data: Any) -> Any:
        """A word in ``confidence`` becomes the neutral default, not an error."""
        return _coerce_float_fields(data, ("confidence",), default=0.5)

    @field_validator("experimental_steps")
    @classmethod
    def validate_steps(cls, v: list[ExperimentalStep]) -> list[ExperimentalStep]:
        """Ensure steps are numbered sequentially."""
        for i, step in enumerate(v, 1):
            if step.step_number != i:
                step.step_number = i
        return v


# =============================================================================
# Evaluation Agent Schemas
# =============================================================================


class GeneratedCode(BaseModel):
    """Generated Python source for a sandboxed evaluation.

    ``plan`` is a compact, human-reviewable summary of what the script does.
    Requiring it keeps the generation focused and gives the evaluation audit a
    reason for the code without storing a second long document.
    """

    code: str = Field(
        ..., description="Complete, runnable Python source for the experiment"
    )
    plan: str = Field(
        default="",
        description="Compact bullet plan (<=5 lines) of what the script does",
    )


class MetricResult(BaseModel):
    """Result of evaluating a single metric.

    The numeric fields accept a numeric string or bool and route anything else
    (a word like ``"inconclusive"``, a list, a dict, ``NaN``) to ``notes`` with
    ``value=None``. Script output therefore can never crash the run here.
    """

    name: str = Field(..., description="Metric name")
    value: Optional[float] = Field(default=None, description="Computed value")
    baseline_value: Optional[float] = Field(
        default=None, description="Baseline value for comparison"
    )
    improvement: Optional[float] = Field(
        default=None, description="Improvement over baseline (fraction)"
    )
    notes: str = Field(default="", description="Additional context")

    @model_validator(mode="before")
    @classmethod
    def coerce_numeric_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        result = dict(data)
        notes = str(result.get("notes") or "")
        for field_name in ("value", "baseline_value", "improvement"):
            if field_name not in result or result[field_name] is None:
                continue
            raw = result[field_name]
            number = _coerce_finite_float(raw)
            if number is None:
                text = " ".join(repr(raw).split())[:200]
                note = (
                    f"{field_name} {text} is not a finite number; kept as text"
                )
                notes = f"{notes}; {note}" if notes else note
                result[field_name] = None
            else:
                result[field_name] = number
        result["notes"] = notes
        return result


class ExperimentUsage(BaseModel):
    """Server-side usage and cost for one brokered Tier 1/2 experiment."""

    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    embeddings: int = 0
    cost_usd: float = 0.0
    models: list[str] = Field(default_factory=list)
    over_cap: bool = False
    caps: dict[str, Any] = Field(default_factory=dict)


class ExperimentEvidence(BaseModel):
    """What an experiment actually measured, and what remains assumed.

    This is the honest split the review gate renders: a Tier 0 result is
    simulation only; a Tier 1/2 result that ran is real evidence about the named
    models and datasets. ``assumed`` carries what the script said it simulated or
    left out. It is recorded in both the evaluation result and the execution
    provenance so a reviewer cannot read one without the other.
    """

    tier: int = 0
    tier_label: str = "simulation only"
    real_evidence: bool = False
    requested_tier: int = 0
    degraded_reason: str = ""
    models_used: list[str] = Field(default_factory=list)
    datasets_used: list[str] = Field(default_factory=list)
    dataset_versions: dict[str, str] = Field(default_factory=dict)
    measured_on: list[str] = Field(default_factory=list)
    assumed: list[str] = Field(default_factory=list)
    usage: Optional[ExperimentUsage] = None


class ExecutionProvenance(BaseModel):
    """Reproducibility provenance for a sandboxed experiment run."""

    backend: Optional[str] = Field(
        default=None, description="Execution backend (docker or cloudrun_job)"
    )
    experiment_id: Optional[str] = Field(
        default=None, description="Unique experiment id"
    )
    result_uri: Optional[str] = Field(
        default=None, description="gs:// prefix containing script, inputs and outputs"
    )
    code_hash: Optional[str] = Field(
        default=None, description="SHA-256 of the executed source code"
    )
    image_digest: Optional[str] = Field(
        default=None, description="Container image digest when the backend knows it"
    )
    started_at: Optional[datetime] = Field(
        default=None, description="UTC start time"
    )
    finished_at: Optional[datetime] = Field(
        default=None, description="UTC finish time"
    )
    #: Tier, resources actually used, and usage/cost (ADR-0014).
    experiment: Optional[ExperimentEvidence] = Field(
        default=None, description="Experiment tier and evidence provenance"
    )


class EvaluationResult(BaseModel):
    """Output of the Evaluation Agent."""

    proposal_id: str = Field(
        default="", description="Reference to the continuation proposal"
    )
    feasibility_score: float = Field(
        ge=0, le=1, description="How feasible is this proposal (0-1)"
    )
    plan: str = Field(
        default="", description="Compact human-reviewable experiment plan"
    )
    code_generated: str = Field(
        default="", description="Python code generated for evaluation"
    )
    execution_output: str = Field(
        default="", description="Stdout from sandboxed execution"
    )
    execution_stderr: str = Field(
        default="", description="Stderr excerpt from sandboxed execution"
    )
    execution_exit_code: Optional[int] = Field(
        default=None, description="Sandbox process exit code, when known"
    )
    execution_success: bool = Field(
        default=False, description="Whether execution completed without errors"
    )
    #: ``""`` when the experiment ran (or was never attempted), ``"experiment"``
    #: when the script ran and failed, ``"infrastructure"`` when the sandbox
    #: could not run the script at all. Only the last case makes the verdict
    #: meaningless for the science and should offer a retry.
    failure_kind: str = Field(
        default="", description="infrastructure, experiment, or empty"
    )
    failure_category: str = Field(
        default="", description="Deploy-readable failure class when known"
    )
    retryable: bool = Field(
        default=False, description="Whether re-running evaluation may help"
    )
    metrics_results: list[MetricResult] = Field(
        default_factory=list, description="Results for each evaluated metric"
    )
    #: Free-text output the script produced that is not a metric (a verdict
    #: string, notes, an unparseable value). Kept so the gate can show it.
    observations: list[str] = Field(
        default_factory=list,
        description="Non-numeric script output preserved for the review gate",
    )
    #: What the tolerant parser coerced, preserved as text, ignored or
    #: truncated. Empty when the output was a clean numeric metrics object.
    parse_notes: list[str] = Field(
        default_factory=list,
        description="Output-parsing notes (coercions, ignored fragments)",
    )
    limitations: list[str] = Field(
        default_factory=list, description="Identified limitations of the approach"
    )
    verdict: str = Field(
        default="",
        description=(
            "Overall verdict: promising, inconclusive, not_viable, or "
            "infrastructure_failed"
        ),
    )
    execution_provenance: Optional[ExecutionProvenance] = Field(
        default=None, description="Where/how the experiment was executed"
    )
    #: Tier, models/datasets actually used, and usage/cost (ADR-0014). A Tier 0
    #: result is labelled "simulation only"; a Tier 1/2 result that ran is real
    #: evidence and may reach a ``promising`` verdict.
    experiment: Optional[ExperimentEvidence] = Field(
        default=None, description="Experiment tier and evidence"
    )
    output_id: str = Field(
        default="", description="Agent output id for provenance lookup"
    )
    provenance: Optional[AgentProvenance] = Field(
        default=None, description="KGPS provenance envelope for this evaluation"
    )

    @model_validator(mode="before")
    @classmethod
    def coerce_feasibility(cls, data: Any) -> Any:
        return _coerce_float_fields(data, ("feasibility_score",), default=0.0)

    @field_validator("verdict")
    @classmethod
    def validate_verdict(cls, v: str) -> str:
        """Normalize verdict."""
        allowed = {
            "promising",
            "inconclusive",
            "not_viable",
            "infrastructure_failed",
            "",
        }
        normalized = v.lower().strip().replace(" ", "_")
        if normalized and normalized not in allowed:
            return "inconclusive"
        return normalized


# =============================================================================
# Synthesis Agent Schemas
# =============================================================================


class GraphUpdate(BaseModel):
    """A single update applied to the knowledge graph."""

    action: str = Field(
        ..., description="create_problem, create_relation, update_status"
    )
    target_id: Optional[str] = Field(
        default=None, description="ID of the created/updated entity"
    )
    details: str = Field(default="", description="Description of what was done")


class SynthesisItem(BaseModel):
    """One proposed canonical change, with its own provenance.

    On the canonical path nothing here is written directly: each item becomes
    a review-queue candidate and only a human approval commits it (ADR-0010).
    """

    action: str = Field(
        ..., description="create_problem, create_relation, or update_status"
    )
    target_id: str = Field(default="", description="Review item or known target id")
    statement: str = Field(default="", description="Problem statement for create")
    relation_type: str = Field(default="", description="Relation type, if any")
    review_item_id: str = Field(default="", description="Queued review item id")
    committable: bool = Field(
        default=True, description="Whether approval can commit this item today"
    )
    commit_blocker: Optional[str] = None
    output_id: str = Field(default="", description="Agent output id")
    provenance: Optional[AgentProvenance] = None


class SynthesisReport(BaseModel):
    """Output of the Synthesis Agent."""

    summary: str = Field(
        ..., min_length=20, description="Summary of the workflow results"
    )
    new_problems: list[str] = Field(
        default_factory=list,
        description="Statements of new problems discovered",
    )
    new_relations: list[dict] = Field(
        default_factory=list,
        description="Relations created (source_id, target_id, type)",
    )
    graph_updates: list[GraphUpdate] = Field(
        default_factory=list, description="All updates applied to the KG"
    )
    source_problem_id: str = Field(
        default="", description="The original problem that was investigated"
    )
    recommendations: list[str] = Field(
        default_factory=list, description="Recommendations for next steps"
    )
    output_id: str = Field(
        default="", description="Agent output id for provenance lookup"
    )
    provenance: Optional[AgentProvenance] = Field(
        default=None, description="KGPS provenance envelope for this report"
    )
    review_item_ids: list[str] = Field(
        default_factory=list,
        description="Canonical-path review items created instead of direct writes",
    )
    items: list[SynthesisItem] = Field(
        default_factory=list,
        description="Per-item outputs, each carrying its own provenance",
    )


# =============================================================================
# Human-in-the-Loop Schemas
# =============================================================================


class HumanCheckpoint(BaseModel):
    """Record of a human decision at a workflow checkpoint."""

    checkpoint_type: CheckpointType
    data: dict = Field(
        default_factory=dict, description="Data presented to the human"
    )
    decision: Optional[CheckpointDecision] = None
    feedback: str = Field(default="", description="Optional human feedback")
    edited_data: Optional[dict] = Field(
        default=None, description="Modified data if decision is EDIT"
    )
    timestamp: datetime = Field(default_factory=_utc_now)


# =============================================================================
# Workflow Summary Schemas
# =============================================================================


class WorkflowSummary(BaseModel):
    """Summary of a workflow run for listing."""

    run_id: str
    status: WorkflowStatus
    current_step: str = Field(default="", description="Current workflow step name")
    created_at: datetime = Field(default_factory=_utc_now)
    updated_at: datetime = Field(default_factory=_utc_now)
    total_steps: int = Field(default=7, description="Steps in the workflow")
    completed_steps: int = Field(
        default=0, description="Steps that have produced state"
    )
    problem_count: int = Field(
        default=0, description="Number of problems ranked"
    )
    selected_problem: Optional[str] = Field(
        default=None, description="Selected problem statement"
    )
    topic_filter: Optional[str] = None
