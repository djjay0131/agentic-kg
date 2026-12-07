"""
Agent workflow API router.

Endpoints for starting, monitoring, and interacting with
research agent workflows.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from agentic_kg.agents.errors import GateMismatchError, WorkflowConflictError
from agentic_kg.agents.experiment_tiers import experiment_options
from agentic_kg.agents.gate_agreement import build_recommendation
from agentic_kg.agents.provenance import AgentOutputStore
from agentic_kg.agents.schemas import (
    CheckpointDecision,
    CheckpointType,
    WorkflowStatus,
)
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from agentic_kg_api.dependencies import get_agent_outputs
from agentic_kg_api.websocket import ws_manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agents", tags=["agents"])

# Module-level runner reference, set during app startup
_runner = None


def set_workflow_runner(runner: Any) -> None:
    """Set the workflow runner instance (called during app startup)."""
    global _runner
    _runner = runner


def _get_runner():
    """Get the workflow runner, raising if not configured."""
    if _runner is None:
        raise HTTPException(
            status_code=503,
            detail="Workflow runner not configured. Agent workflows are not available.",
        )
    return _runner


# --- Request/Response schemas ---


class StartWorkflowRequest(BaseModel):
    """Request to start a new workflow.

    ``domain_filter`` is the name the Workflows UI sends; ``topic_filter`` is
    the name the runner has always used. Both are accepted so the UI's payload
    is not silently dropped by Pydantic's extra-field handling (the request
    used to answer 200 while ignoring the filter).
    """

    topic_filter: Optional[str] = None
    domain_filter: Optional[str] = None
    status_filter: Optional[str] = None
    max_problems: int = Field(default=20, ge=1, le=100)
    min_confidence: float = Field(default=0.3, ge=0.0, le=1.0)
    #: Opaque marker stored on the run (e.g. "post-deploy-ui-suite"). It does
    #: not filter ranking; it lets an automated suite find and cancel only the
    #: runs it created. Empty for a human-started workflow.
    tag: Optional[str] = None


class StartWorkflowResponse(BaseModel):
    """Response after starting a workflow."""

    run_id: str
    status: str = "running"
    websocket_url: str


class CheckpointDecisionRequest(BaseModel):
    """Request to submit a human decision at a checkpoint."""

    decision: CheckpointDecision
    feedback: str = ""
    edited_data: Optional[dict[str, Any]] = None


class WorkflowStatusResponse(BaseModel):
    """Workflow status summary.

    ``step_started_at`` is when the current step (or the dispatched worker)
    started, so the UI can show elapsed time for a long background step rather
    than only the run's creation time. ``lease_until`` is empty unless a
    background execution owns the run; an expired lease is what turns a dead
    worker into a visible ``failed`` state.
    """

    run_id: str
    status: str
    current_step: str
    created_at: str
    updated_at: str
    step_started_at: str = ""
    lease_until: str = ""
    tag: str = ""
    total_steps: int = 7
    completed_steps: int = 0
    error: str = ""
    #: Dispatch evidence: ``job`` or ``in_request``; ``dispatched`` /
    #: ``refused`` / ``failed`` / ``inline``; the Cloud Run operation name on a
    #: successful hand-off; and the refusal/error text. A stuck run can always
    #: be explained without reading logs.
    execution_mode: str = ""
    dispatch_result: str = ""
    job_execution: str = ""
    dispatch_error: str = ""
    dispatched_at: str = ""
    worker_started_at: str = ""
    heartbeat_at: str = ""
    #: Why the run failed, when it did. ``dispatch_watchdog`` / ``worker_lost``
    #: are recoverable and expose ``retryable``; any other kind is a real error.
    failure_kind: str = ""
    retryable: bool = False
    dispatch_latency_seconds: Optional[float] = None


class WorkflowStateResponse(BaseModel):
    """Full workflow state."""

    run_id: str
    status: str
    current_step: str
    created_at: str = ""
    updated_at: str = ""
    step_started_at: str = ""
    topic_filter: Optional[str] = None
    tag: Optional[str] = None
    ranked_problems: list[dict] = []
    selected_problem_id: Optional[str] = None
    proposal: Optional[dict] = None
    evaluation_result: Optional[dict] = None
    synthesis_report: Optional[dict] = None
    messages: list[dict] = []
    errors: list[str] = []
    #: The gate the durable state is waiting at (``None`` while a step runs or
    #: after it is terminal). The detail page must offer this gate's decision,
    #: not the one an old in-memory checkpoint named.
    pending_gate: Optional[str] = None
    #: The agent's own pre-decision recommendation for ``pending_gate``.
    gate_recommendation: Optional[dict] = None
    #: The experiment tier/budget the human approved (ADR-0014), when present.
    experiment_config: Optional[dict] = None
    #: The tier menu the approve_proposal gate renders: availability, models,
    #: datasets and caps. Availability degrades a tier to Tier 0 when its
    #: infrastructure is not applied.
    experiment_options: Optional[dict] = None
    execution_mode: str = ""
    dispatch_result: str = ""
    job_execution: str = ""
    dispatch_error: str = ""
    dispatched_at: str = ""
    worker_started_at: str = ""
    heartbeat_at: str = ""
    lease_until: str = ""
    #: Why the run failed, when it did. ``dispatch_watchdog`` / ``worker_lost``
    #: are recoverable and expose ``retryable``; any other kind is a real error.
    failure_kind: str = ""
    retryable: bool = False
    dispatch_latency_seconds: Optional[float] = None


# --- Helpers ---

_GATE_NAMES = frozenset(gate.value for gate in CheckpointType)


def _pending_gate(state: dict[str, Any]) -> Optional[str]:
    """The gate a freshly read state is waiting at, if any."""
    step = str(state.get("current_step") or "")
    if state.get("status") == WorkflowStatus.WAITING_CHECKPOINT.value:
        if step in _GATE_NAMES:
            return step
    return None


def _gate_recommendation(
    gate: Optional[str], state: dict[str, Any]
) -> Optional[dict[str, Any]]:
    """The agent's own recommendation for the pending gate."""
    if not gate:
        return None
    recommendation = build_recommendation(gate, state)
    return recommendation.model_dump(mode="json") if recommendation else None


def _failure_fields(meta: dict[str, Any]) -> dict[str, Any]:
    """Recoverable-failure evidence for a list/detail row.

    ``failure_kind`` lets the UI tell a real error from a dispatch/worker
    failure a human can retry, and ``retryable`` gates the Retry step action.
    """
    latency = meta.get("dispatch_latency_seconds")
    try:
        latency_value = float(latency) if latency is not None else None
    except (TypeError, ValueError):
        latency_value = None
    return {
        "failure_kind": str(meta.get("failure_kind") or ""),
        "retryable": bool(meta.get("retryable")),
        "dispatch_latency_seconds": latency_value,
    }


def _experiment_fields(state: dict[str, Any]) -> dict[str, Any]:
    """Tier config + menu for the gate (ADR-0014); never fails a response."""
    try:
        options = experiment_options()
    except Exception as exc:  # noqa: BLE001 - the workflow read must not 500
        logger.warning("could not build experiment options: %s", exc)
        options = None
    return {
        "experiment_config": state.get("experiment_config"),
        "experiment_options": options,
    }


def _conflict_response(exc: WorkflowConflictError) -> HTTPException:
    """A 409 that names the actual pending gate for the UI to refetch."""
    if isinstance(exc, GateMismatchError):
        detail: dict[str, Any] = {
            "message": str(exc),
            "requested_gate": exc.requested_gate,
            "pending_gate": exc.pending_gate,
        }
    else:
        detail = {"message": str(exc), "run_id": exc.run_id}
    return HTTPException(status_code=409, detail=detail)


def _state_response(runner: Any, state: dict[str, Any]) -> WorkflowStateResponse:
    """Build the UI's full-state payload from a runner state dict."""
    run_id = str(state.get("run_id") or "")
    meta = runner.get_run_metadata(run_id)
    pending_gate = _pending_gate(state)
    return WorkflowStateResponse(
        run_id=run_id,
        status=state.get("status", "unknown"),
        current_step=state.get("current_step", ""),
        created_at=str(meta.get("created_at") or state.get("created_at") or ""),
        updated_at=str(meta.get("updated_at") or state.get("updated_at") or ""),
        step_started_at=str(meta.get("step_started_at") or ""),
        topic_filter=state.get("topic_filter"),
        tag=state.get("tag") or meta.get("tag"),
        ranked_problems=state.get("ranked_problems", []),
        selected_problem_id=state.get("selected_problem_id"),
        proposal=state.get("proposal"),
        evaluation_result=state.get("evaluation_result"),
        synthesis_report=state.get("synthesis_report"),
        messages=state.get("messages", []),
        errors=state.get("errors", []),
        pending_gate=pending_gate,
        gate_recommendation=_gate_recommendation(pending_gate, state),
        execution_mode=str(meta.get("execution_mode") or ""),
        dispatch_result=str(meta.get("dispatch_result") or ""),
        job_execution=str(meta.get("job_execution") or ""),
        dispatch_error=str(meta.get("dispatch_error") or ""),
        dispatched_at=str(meta.get("dispatched_at") or ""),
        worker_started_at=str(meta.get("worker_started_at") or ""),
        heartbeat_at=str(meta.get("heartbeat_at") or ""),
        lease_until=str(meta.get("lease_until") or ""),
        **_failure_fields(meta),
        **_experiment_fields(state),
    )


# --- Endpoints ---


@router.post(
    "/workflows",
    response_model=StartWorkflowResponse,
    status_code=202,
)
async def start_workflow(request: StartWorkflowRequest) -> StartWorkflowResponse:
    """Create a workflow and run ranking in the background.

    The response is the run row, not the finished ranking. Ranking makes paid
    LLM calls and can take minutes; the UI already polls the detail endpoint.
    When no background dispatcher is configured the runner advances in-request
    and the returned status is already ``waiting_checkpoint``.
    """
    runner = _get_runner()
    try:
        run_id, _dispatched = await runner.start_workflow_async(
            topic_filter=request.topic_filter or request.domain_filter,
            status_filter=request.status_filter,
            max_problems=request.max_problems,
            min_confidence=request.min_confidence,
            tag=request.tag,
        )
        summary = await runner.get_status(run_id)
        return StartWorkflowResponse(
            run_id=run_id,
            status=summary.status.value,
            websocket_url=f"/ws/workflows/{run_id}",
        )
    except Exception as e:
        logger.error(f"Failed to start workflow: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/workflows", response_model=list[WorkflowStatusResponse])
async def list_workflows(
    tag: Optional[str] = None,
    include_tagged: bool = False,
) -> list[WorkflowStatusResponse]:
    """List tracked workflows from run metadata only (one store query).

    Deploy/e2e runs are tagged; they are hidden from the default list so a
    deployment does not clutter a human's page. Pass ``include_tagged=true``
    to show them, or ``tag=<name>`` to show exactly one suite's runs.

    ``completed_steps``/``total_steps`` come from the persisted run metadata.
    The old implementation called ``get_status`` per run, which reloaded each
    run's checkpoint and re-ran the lease sweep - the 15-25 s list.
    """
    import time

    started = time.perf_counter()
    runner = _get_runner()
    workflows = await runner.sweep_and_list_workflows()
    rows: list[WorkflowStatusResponse] = []
    for w in workflows:
        row_tag = str(w.get("tag") or "")
        if tag is not None:
            if row_tag != tag:
                continue
        elif row_tag and not include_tagged:
            continue
        rows.append(
            WorkflowStatusResponse(
                run_id=w["run_id"],
                status=w.get("status", "unknown"),
                current_step=w.get("current_step", ""),
                created_at=w.get("created_at", ""),
                updated_at=w.get("updated_at", ""),
                step_started_at=w.get("step_started_at", ""),
                lease_until=w.get("lease_until", ""),
                tag=row_tag,
                total_steps=int(w.get("total_steps") or 7),
                completed_steps=int(w.get("completed_steps") or 0),
                error=w.get("error", ""),
                execution_mode=w.get("execution_mode", ""),
                dispatch_result=w.get("dispatch_result", ""),
                job_execution=w.get("job_execution", ""),
                dispatch_error=w.get("dispatch_error", ""),
                dispatched_at=w.get("dispatched_at", ""),
                worker_started_at=w.get("worker_started_at", ""),
                heartbeat_at=w.get("heartbeat_at", ""),
                **_failure_fields(w),
            )
        )
    logger.info(
        "workflow list: %d visible row(s) in %.0f ms",
        len(rows),
        (time.perf_counter() - started) * 1000,
    )
    return rows


@router.get("/workflows/{run_id}", response_model=WorkflowStateResponse)
async def get_workflow(run_id: str) -> WorkflowStateResponse:
    """Get the full state of a workflow with one checkpoint load.

    Returns 404 for an unknown run id. This is what issue #76 was about: the
    runner used to resolve an unknown id to an empty state, so this endpoint
    answered 200 and callers could not tell "missing" from "present".
    """
    import time

    started = time.perf_counter()
    runner = _get_runner()
    # Close a dead worker before presenting state. Metadata-only; the detail
    # read below is the single checkpoint load.
    try:
        await runner.expire_stale_leases()
    except Exception:  # noqa: BLE001 - a sweep failure must not break detail
        logger.warning("could not expire stale workflow leases")
    try:
        state, meta = await runner.get_workflow_snapshot(run_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Workflow {run_id} not found")
    except Exception as e:
        logger.error(f"Failed to read workflow {run_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    errors = list(state.get("errors", []))
    # A failure recorded before the first checkpoint lives only in the
    # runner's metadata; surface it here so the detail page shows the reason.
    last_error = str(meta.get("error") or "")
    if last_error and last_error not in errors:
        errors.append(last_error)
    pending_gate = _pending_gate(state)
    response = WorkflowStateResponse(
        run_id=state.get("run_id", run_id),
        status=state.get("status") or "unknown",
        current_step=state.get("current_step", ""),
        created_at=str(meta.get("created_at") or state.get("created_at") or ""),
        updated_at=str(meta.get("updated_at") or state.get("updated_at") or ""),
        step_started_at=str(meta.get("step_started_at") or ""),
        topic_filter=state.get("topic_filter") or meta.get("topic_filter"),
        tag=state.get("tag") or meta.get("tag"),
        ranked_problems=state.get("ranked_problems", []),
        selected_problem_id=state.get("selected_problem_id"),
        proposal=state.get("proposal"),
        evaluation_result=state.get("evaluation_result"),
        synthesis_report=state.get("synthesis_report"),
        messages=state.get("messages", []),
        errors=errors,
        pending_gate=pending_gate,
        gate_recommendation=_gate_recommendation(pending_gate, state),
        execution_mode=str(meta.get("execution_mode") or ""),
        dispatch_result=str(meta.get("dispatch_result") or ""),
        job_execution=str(meta.get("job_execution") or ""),
        dispatch_error=str(meta.get("dispatch_error") or ""),
        dispatched_at=str(meta.get("dispatched_at") or ""),
        worker_started_at=str(meta.get("worker_started_at") or ""),
        heartbeat_at=str(meta.get("heartbeat_at") or ""),
        lease_until=str(meta.get("lease_until") or ""),
        **_failure_fields(meta),
        **_experiment_fields(state),
    )
    logger.info(
        "workflow detail %s: one checkpoint load in %.0f ms",
        run_id,
        (time.perf_counter() - started) * 1000,
    )
    return response


@router.post(
    "/workflows/{run_id}/checkpoints/{checkpoint_type}",
    status_code=202,
)
async def submit_checkpoint(
    run_id: str,
    checkpoint_type: CheckpointType,
    request: CheckpointDecisionRequest,
) -> WorkflowStateResponse:
    """Persist a human decision and run the next step in the background.

    The decision is durable before the response (a lost click is worse than a
    slow step). When a dispatcher is configured the response shows the runner
    as ``running`` with the next step; otherwise the step ran in-request and
    the response is the new gate. A rejection stays in-request because it only
    closes the graph thread and does no paid work.
    """
    runner = _get_runner()
    try:
        state, dispatched = await runner.submit_checkpoint(
            run_id=run_id,
            checkpoint_type=checkpoint_type,
            decision=request.decision,
            feedback=request.feedback,
            edited_data=request.edited_data,
        )

        # Notify WebSocket clients
        await ws_manager.send_step_update(
            run_id,
            step=checkpoint_type.value,
            status="decided",
            data={"decision": request.decision.value, "dispatched": dispatched},
        )

        meta = runner.get_run_metadata(run_id)
        pending_gate = _pending_gate(state)
        return WorkflowStateResponse(
            run_id=state.get("run_id", run_id),
            status=state.get("status", "unknown"),
            current_step=state.get("current_step", ""),
            created_at=str(meta.get("created_at") or state.get("created_at") or ""),
            updated_at=str(meta.get("updated_at") or state.get("updated_at") or ""),
            step_started_at=str(meta.get("step_started_at") or ""),
            topic_filter=state.get("topic_filter"),
            tag=state.get("tag") or meta.get("tag"),
            ranked_problems=state.get("ranked_problems", []),
            selected_problem_id=state.get("selected_problem_id"),
            proposal=state.get("proposal"),
            evaluation_result=state.get("evaluation_result"),
            synthesis_report=state.get("synthesis_report"),
            messages=state.get("messages", []),
            errors=state.get("errors", []),
            pending_gate=pending_gate,
            gate_recommendation=_gate_recommendation(pending_gate, state),
            execution_mode=str(meta.get("execution_mode") or ""),
            dispatch_result=str(meta.get("dispatch_result") or ""),
            job_execution=str(meta.get("job_execution") or ""),
            dispatch_error=str(meta.get("dispatch_error") or ""),
        dispatched_at=str(meta.get("dispatched_at") or ""),
        worker_started_at=str(meta.get("worker_started_at") or ""),
        heartbeat_at=str(meta.get("heartbeat_at") or ""),
        lease_until=str(meta.get("lease_until") or ""),
        **_failure_fields(meta),
        **_experiment_fields(state),
    )
    except GateMismatchError as exc:
        raise _conflict_response(exc)
    except WorkflowConflictError as exc:
        raise _conflict_response(exc)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Workflow {run_id} not found")
    except Exception as e:
        logger.error(f"Checkpoint submission failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post(
    "/workflows/{run_id}/evaluation/retry",
    status_code=202,
)
async def retry_evaluation(run_id: str) -> WorkflowStateResponse:
    """Re-run evaluation from the already-approved proposal.

    Offered at the review gate after an *infrastructure* failure (the Sandbox
    never ran the script). It does not replay ranking or continuation and does
    not overwrite a scientific result; it re-dispatches the evaluation step.
    """
    runner = _get_runner()
    try:
        state, dispatched = await runner.retry_evaluation(run_id)
        await ws_manager.send_step_update(
            run_id,
            step="evaluation",
            status="retried",
            data={"dispatched": dispatched},
        )
        return _state_response(runner, state)
    except GateMismatchError as exc:
        raise _conflict_response(exc)
    except WorkflowConflictError as exc:
        raise _conflict_response(exc)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Workflow {run_id} not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={"message": str(exc)})
    except Exception as e:
        logger.error(f"Evaluation retry failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post(
    "/workflows/{run_id}/retry",
    status_code=202,
)
async def retry_step(run_id: str) -> WorkflowStateResponse:
    """Retry the step a dispatch/worker failure interrupted.

    A run failed because no worker started (or the worker died) keeps its
    applied gate decision; this re-dispatches that same step without asking the
    human to decide the gate again. Covers ranking (start), continuation
    (select_problem), evaluation (approve_proposal) and synthesis
    (review_evaluation). A run that failed for a real error answers 409.
    """
    runner = _get_runner()
    try:
        state, dispatched = await runner.retry_step(run_id)
        await ws_manager.send_step_update(
            run_id,
            step=str(state.get("current_step") or ""),
            status="retried",
            data={"dispatched": dispatched},
        )
        return _state_response(runner, state)
    except GateMismatchError as exc:
        raise _conflict_response(exc)
    except WorkflowConflictError as exc:
        raise _conflict_response(exc)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Workflow {run_id} not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={"message": str(exc)})
    except Exception as e:
        logger.error(f"Step retry failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/workflows/{run_id}")
async def cancel_workflow(run_id: str) -> dict:
    """Cancel a running workflow."""
    runner = _get_runner()
    try:
        await runner.cancel_workflow(run_id)
        return {"status": "cancelled", "run_id": run_id}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Workflow {run_id} not found")


# --- Provenance ---


class ProvenanceResponse(BaseModel):
    """The provenance envelope for one agent output."""

    output_id: str
    run_id: str
    trace_id: str
    agent: str
    source: str
    model: Optional[str] = None
    prompt_version: str = ""
    output_kind: str = ""
    derived_from: list[str] = []
    provenance: dict[str, Any]
    canonical_available: bool = False
    canonical_error: Optional[str] = None
    explanations: list[dict[str, Any]] = []


def _canonical_explanations(citation_ids: list[str]) -> tuple[bool, Optional[str], list[dict]]:
    """KGPS ``explain`` payloads for the cited assertions, if available."""
    if not citation_ids:
        return True, None, []
    try:
        from agentic_kg.migration.canonical_read import (
            canonical_read_target_from_env,
            open_canonical_reader,
        )
        from kgps import ProvenanceService, catalog_for
        from kgps.api import ProvenanceAPI
    except Exception as exc:  # noqa: BLE001 - optional extra
        return False, f"KGPS/canonical reader unavailable: {type(exc).__name__}", []

    reader = None
    try:
        reader = open_canonical_reader(canonical_read_target_from_env())
        service = ProvenanceService(catalog_for(reader), _NullEvidenceLookup())
        api = ProvenanceAPI(service)
        return True, None, [api.explain(assertion_id) for assertion_id in citation_ids]
    except Exception as exc:  # noqa: BLE001 - a read failure is reported, not raised
        return False, f"{type(exc).__name__}: {exc}", []
    finally:
        driver = getattr(reader, "_driver", None)
        close = getattr(driver, "close", None)
        if callable(close):
            close()


class _NullEvidenceLookup:
    """Evidence content lives in the KGIS ledger, not the canonical reader.

    KGPS reports a dangling-evidence gap for each unresolved link; that is the
    honest answer here, and it still shows the assertion and evidence ids.
    """

    def get(self, evidence_id: str) -> None:
        return None


@router.get("/outputs/{output_id}/provenance", response_model=ProvenanceResponse)
def get_output_provenance(
    output_id: str,
    store: AgentOutputStore = Depends(get_agent_outputs),
) -> ProvenanceResponse:
    """Return the KGPS provenance envelope for one agent output."""
    output = store.get(output_id)
    if output is None:
        raise HTTPException(status_code=404, detail=f"Agent output not found: {output_id}")
    citation_ids = [c.assertion_id for c in output.provenance.citations]
    canonical_available, canonical_error, explanations = _canonical_explanations(
        citation_ids
    )
    return ProvenanceResponse(
        output_id=output.id,
        run_id=output.run_id,
        trace_id=output.trace_id,
        agent=output.agent,
        source=output.source,
        model=output.model,
        prompt_version=output.prompt_version,
        output_kind=output.output_kind,
        derived_from=output.provenance.derived_from,
        provenance=output.provenance.model_dump(mode="json"),
        canonical_available=canonical_available,
        canonical_error=canonical_error,
        explanations=explanations,
    )


# --- WebSocket endpoint ---


@router.websocket("/ws/workflows/{run_id}")
async def workflow_websocket(websocket: WebSocket, run_id: str) -> None:
    """WebSocket endpoint for real-time workflow updates."""
    await ws_manager.connect(websocket, run_id)
    try:
        while True:
            # Keep connection alive; client can send pings
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket, run_id)
