"""
Research workflow state for LangGraph.

Defines the shared state that flows through the agent workflow graph.
Each agent node reads from and writes to this state.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional, TypedDict

from agentic_kg.agents.schemas import (
    HumanCheckpoint,
    WorkflowStatus,
)


class ResearchState(TypedDict, total=False):
    """
    Shared state for the research workflow graph.

    LangGraph passes this state between nodes. Each agent reads its
    inputs and writes its outputs to this dict.
    """

    # --- Workflow metadata ---
    run_id: str
    trace_id: Optional[str]  # Audit trace id; defaults to run_id
    status: str  # WorkflowStatus value
    current_step: str
    created_at: str  # ISO format
    updated_at: str

    # --- Input / filters ---
    topic_filter: Optional[str]
    status_filter: Optional[str]
    max_problems: int
    min_confidence: float
    #: When set, ranking is restricted to these problem ids (a cycle hands one
    #: selected candidate to each workflow).
    candidate_problem_ids: list[str]

    # --- Ranking Agent output ---
    ranked_problems: list[dict]  # Serialized RankedProblem dicts
    total_candidates: int

    # --- Human checkpoint: select problem ---
    selected_problem_id: Optional[str]
    selected_problem_statement: Optional[str]

    # --- Continuation Agent output ---
    proposal: Optional[dict]  # Serialized ContinuationProposal
    proposal_approved: bool

    # --- Experiment tier (ADR-0014), chosen at approve_proposal ---
    #: ``{tier, models, datasets, budget_usd}`` as approved by the human.
    experiment_config: Optional[dict]
    #: The tier the human asked for before availability degraded it.
    experiment_requested_tier: Optional[int]

    # --- Evaluation Agent output ---
    evaluation_result: Optional[dict]  # Serialized EvaluationResult
    evaluation_approved: bool

    # --- Synthesis Agent output ---
    synthesis_report: Optional[dict]  # Serialized SynthesisReport

    # --- Audit trail ---
    messages: list[dict]  # Log of agent actions
    human_checkpoints: list[dict]  # Serialized HumanCheckpoint records
    errors: list[str]
    #: Per-call token usage (input/reasoning/output) so budgets can be tuned
    #: from evidence. Written by ``BaseAgent._record_llm_usage``.
    llm_usage: list[dict]


def create_initial_state(
    topic_filter: Optional[str] = None,
    status_filter: Optional[str] = None,
    max_problems: int = 20,
    min_confidence: float = 0.3,
    candidate_problem_ids: Optional[list[str]] = None,
) -> ResearchState:
    """Create a fresh workflow state with defaults."""
    now = datetime.now(timezone.utc).isoformat()
    run_id = str(uuid.uuid4())
    return ResearchState(
        run_id=run_id,
        trace_id=run_id,
        status=WorkflowStatus.PENDING.value,
        current_step="",
        created_at=now,
        updated_at=now,
        topic_filter=topic_filter,
        status_filter=status_filter,
        max_problems=max_problems,
        min_confidence=min_confidence,
        candidate_problem_ids=list(candidate_problem_ids or []),
        ranked_problems=[],
        total_candidates=0,
        selected_problem_id=None,
        selected_problem_statement=None,
        proposal=None,
        proposal_approved=False,
        experiment_config=None,
        experiment_requested_tier=None,
        evaluation_result=None,
        evaluation_approved=False,
        synthesis_report=None,
        messages=[],
        human_checkpoints=[],
        errors=[],
        llm_usage=[],
    )


def add_message(state: ResearchState, agent: str, content: str) -> ResearchState:
    """Add an audit message to the state."""
    messages = list(state.get("messages", []))
    messages.append(
        {
            "agent": agent,
            "content": content,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    return {**state, "messages": messages, "updated_at": datetime.now(timezone.utc).isoformat()}


def add_checkpoint(state: ResearchState, checkpoint: HumanCheckpoint) -> ResearchState:
    """Record a human checkpoint decision."""
    checkpoints = list(state.get("human_checkpoints", []))
    checkpoints.append(checkpoint.model_dump(mode="json"))
    return {**state, "human_checkpoints": checkpoints}


def add_error(state: ResearchState, error: str) -> ResearchState:
    """Record an error."""
    errors = list(state.get("errors", []))
    errors.append(error)
    return {**state, "errors": errors, "status": WorkflowStatus.FAILED.value}
