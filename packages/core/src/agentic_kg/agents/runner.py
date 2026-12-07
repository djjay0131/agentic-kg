"""
Workflow runner and session management.

Manages workflow lifecycle: start, resume after checkpoints,
query status, and list active/completed workflows.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from langgraph.checkpoint.memory import MemorySaver

from agentic_kg.agents.checkpoints import CheckpointManager
from agentic_kg.agents.config import AgentConfig, get_agent_config
from agentic_kg.agents.continuation import ContinuationAgent
from agentic_kg.agents.dispatch import (
    DispatchOutcome,
    WorkflowDispatcher,
    is_permission_denied,
)
from agentic_kg.agents.errors import (
    CheckpointConflictError,
    GateMismatchError,
    WorkflowConflictError,
)
from agentic_kg.agents.evaluation import EvaluationAgent
from agentic_kg.agents.graph_port import (
    SOURCE_CANONICAL,
    GraphPort,
    build_graph_port,
)
from agentic_kg.agents.provenance import AgentOutputStore, InMemoryAgentOutputStore
from agentic_kg.agents.ranking import RankingAgent
from agentic_kg.agents.sandbox import (
    ExecutionBackend,
    ExecutionOperationError,
    create_execution_backend,
    is_execution_terminal,
    is_operation,
    operation_execution_name,
)
from agentic_kg.agents.schemas import (
    CheckpointDecision,
    CheckpointType,
    WorkflowStatus,
    WorkflowSummary,
)
from agentic_kg.agents.state import ResearchState, add_message, create_initial_state
from agentic_kg.agents.synthesis import SynthesisAgent
from agentic_kg.agents.workflow import build_workflow

logger = logging.getLogger(__name__)

#: Nodes the graph interrupts before; the run is waiting for a human at one.
_GATE_STEPS = frozenset(
    {"select_problem", "approve_proposal", "review_evaluation"}
)
#: A run in one of these states is over; a pending gate is not a live wait.
_TERMINAL_STATUSES = frozenset(
    {
        WorkflowStatus.COMPLETED.value,
        WorkflowStatus.FAILED.value,
        WorkflowStatus.CANCELLED.value,
        WorkflowStatus.REJECTED.value,
    }
)


#: How long a running execution owns the run before another process may close
#: it. The worker extends this every heartbeat while it is alive, so a lease
#: only expires after a crash, a killed Job execution or a lost instance.
DEFAULT_LEASE_SECONDS = 180.0
DEFAULT_HEARTBEAT_SECONDS = 15.0
#: How long a decision that was handed to a background Job may sit without the
#: worker reporting that it started. Dispatch only proves Cloud Run *accepted*
#: the execution; a rejected entrypoint, a missing secret or a malformed args
#: override leaves the run with no worker at all. This bound turns that into a
#: named, recoverable failure instead of an eternal gate with a consumed
#: decision. Cloud Run Job cold starts are normally 40-75 s but can be much
#: slower when the platform is busy, so the default is generous and can be
#: raised with ``WORKFLOW_DISPATCH_WATCHDOG_SECONDS``.
DEFAULT_DISPATCH_WATCHDOG_SECONDS = 300.0
#: The hard ceiling for a dispatched step even when the Cloud Run execution is
#: still reported as pending/starting. A worker that never starts must not hold
#: a run forever; past this bound it is failed even if the execution is not yet
#: terminal.
DEFAULT_DISPATCH_HARD_CEILING_SECONDS = 600.0
LEASE_SECONDS_ENV = "WORKFLOW_LEASE_SECONDS"
HEARTBEAT_SECONDS_ENV = "WORKFLOW_HEARTBEAT_SECONDS"
DISPATCH_WATCHDOG_SECONDS_ENV = "WORKFLOW_DISPATCH_WATCHDOG_SECONDS"
DISPATCH_HARD_CEILING_SECONDS_ENV = "WORKFLOW_DISPATCH_HARD_CEILING_SECONDS"

#: Why a run failed. A dispatch/worker failure is recoverable: the decision is
#: still persisted, the worker never did the work, and a human can retry the
#: step. Every other failure is a real error and is not retryable.
FAILURE_KIND_DISPATCH_WATCHDOG = "dispatch_watchdog"
FAILURE_KIND_WORKER_LOST = "worker_lost"
FAILURE_KIND_ERROR = "error"
FAILURE_KIND_STALE = "stale"
RETRYABLE_FAILURE_KINDS = frozenset(
    {FAILURE_KIND_DISPATCH_WATCHDOG, FAILURE_KIND_WORKER_LOST}
)

#: The agent step each gate decision runs (the metadata's in-flight step name)
#: mapped to the graph node whose resume route starts it. Retrying a failed step
#: rewinds to that predecessor so the graph runs the step again without asking
#: the human at the gate.
_RETRY_PREDECESSOR = {
    "continuation": "select_problem",
    "evaluation": "approve_proposal",
    "synthesis": "review_evaluation",
}


def _positive_seconds(env_name: str, default: float) -> float:
    raw = os.getenv(env_name, str(default))
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{env_name} must be a number; got {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{env_name} must be positive; got {value}")
    return value


def _lease_seconds() -> float:
    return _positive_seconds(LEASE_SECONDS_ENV, DEFAULT_LEASE_SECONDS)


def _heartbeat_seconds() -> float:
    return _positive_seconds(HEARTBEAT_SECONDS_ENV, DEFAULT_HEARTBEAT_SECONDS)


def _dispatch_watchdog_seconds() -> float:
    return _positive_seconds(
        DISPATCH_WATCHDOG_SECONDS_ENV, DEFAULT_DISPATCH_WATCHDOG_SECONDS
    )


def _dispatch_hard_ceiling_seconds() -> float:
    return _positive_seconds(
        DISPATCH_HARD_CEILING_SECONDS_ENV,
        DEFAULT_DISPATCH_HARD_CEILING_SECONDS,
    )


def _parse_timestamp(raw: object) -> datetime | None:
    """Parse a persisted ISO timestamp, returning ``None`` for a missing/bad one."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _execution_short_name(value: object) -> str:
    """The execution *short* name from a Cloud Run resource name, or ``""``.

    The two sides of a dispatch record the same execution differently: the
    ``:run`` operation returns the long-running Operation name, the completed
    operation's response names the Execution as ``.../executions/<short>``, and
    the worker reports ``CLOUD_RUN_EXECUTION`` as just ``<short>``. Comparing
    those raw strings never matches on real staging (an operation path is not an
    execution path). This normalises both to the short name; an operation name
    or anything else that is not an execution cannot be reduced to one, so it
    returns ``""`` and the caller treats the run id as the identity.
    """
    text = str(value or "").strip().rstrip("/")
    if not text:
        return ""
    if "/executions/" in text:
        remainder = text.rsplit("/executions/", 1)[1]
        return remainder.split("/", 1)[0]
    if "/" in text:
        # An operation (``.../operations/<uuid>``) or another resource: not an
        # execution short name.
        return ""
    return text


def _worker_owns_run(meta: Mapping[str, Any], execution: object) -> bool:
    """Whether ``execution`` identifies the attempt this run currently records.

    Only two genuinely different, resolvable execution short names mean the run
    belongs to another attempt (a superseded retry). An operation name, a missing
    name or an in-process heartbeat (``execution=""``) cannot disprove ownership,
    so the run id remains the identity and the worker is allowed through.
    """
    worker_name = _execution_short_name(execution)
    stored_name = _execution_short_name(
        meta.get("job_execution")
    ) or _execution_short_name(meta.get("job_operation"))
    return not (worker_name and stored_name and worker_name != stored_name)


@dataclass
class _DispatchExecutionEvidence:
    """What the platform reports about a dispatched run.

    ``terminal`` is ``True`` (finished), ``False`` (still starting) or ``None``
    (unknown: no client or the read failed), so the watchdog can fall back to
    the time-based bound. ``error`` carries an operation-level failure message.
    ``execution``/``operation`` are resource names once known, so the sweep can
    persist the resolved execution and skip the extra operation read next time.
    """

    terminal: bool | None = None
    error: str = ""
    execution: str = ""
    operation: str = ""


def _remember_dispatch_resources(evidence: _DispatchExecutionEvidence) -> Any:
    """A metadata mutation that persists the resolved dispatch resource names."""

    def _mutate(meta: dict) -> dict:
        if evidence.execution:
            meta["job_execution"] = evidence.execution
        if evidence.operation:
            meta["job_operation"] = evidence.operation
        return meta

    return _mutate


class WorkflowRunner:
    """
    Manages research workflow sessions.

    Provides start/resume/status/list operations over compiled
    LangGraph workflows with persistent checkpointing.
    """

    def __init__(
        self,
        llm_client: Any,
        repository: Any,
        search_service: Any | None = None,
        relation_service: Any | None = None,
        config: AgentConfig | None = None,
        checkpointer: Any | None = None,
        graph_source: str | None = None,
        canonical_reader: Any | None = None,
        canonical_sink: Any | None = None,
        output_store: AgentOutputStore | None = None,
        graph_port: GraphPort | None = None,
        sandbox: ExecutionBackend | None = None,
        dispatcher: WorkflowDispatcher | None = None,
        broker_client: Any | None = None,
    ) -> None:
        self._llm = llm_client
        self._repo = repository
        self._search = search_service
        self._relations = relation_service
        self._config = config or get_agent_config()
        self._checkpointer = checkpointer or MemorySaver()
        self._workflows: dict[str, dict] = {}  # run_id -> metadata
        #: run id -> revision of the durable metadata this process last read or
        #: wrote. Metadata writes are compare-and-set on it.
        self._run_revisions: dict[str, int] = {}
        #: run id -> last durable metadata snapshot, used to replay only this
        #: process's changes when a write loses a race instead of clobbering the
        #: newer stored row.
        self._run_baselines: dict[str, dict] = {}
        self._source = graph_source or self._config.graph_source
        self._reader = canonical_reader
        self._output_store = output_store or InMemoryAgentOutputStore()
        self._sandbox = sandbox
        self._dispatcher = dispatcher
        #: Optional worker-side broker usage reader (ADR-0014); tests inject a
        #: direct BrokerService, production builds an HTTP client lazily.
        self._broker_client = broker_client
        self._namespace = os.getenv("KGCS_CANONICAL_NAMESPACE", "canon")

        # ADR-0010: one port per runner, shared by the agents that read it.
        # A caller may inject the port directly (the compiled-graph e2e does);
        # otherwise it is built from the configured source.
        self._port = graph_port or build_graph_port(
            self._source,
            repository=self._repo,
            search_service=self._search,
            relation_service=self._relations,
            reader=self._reader,
        )

        sink = canonical_sink
        namespace = None
        if self._source == SOURCE_CANONICAL:
            if sink is None:
                from agentic_kg.knowledge_graph.review_items import (
                    ReviewItemRepository,
                )

                sink = ReviewItemRepository(self._repo)
            namespace = getattr(sink, "namespace", None)
            if namespace:
                self._namespace = namespace
            # A canonical run needs the opt-in extra for candidate payloads.
            from agentic_kg.migration.imports import require_kg_contracts

            require_kg_contracts()

        common = dict(
            llm_client=self._llm,
            repository=self._repo,
            search_service=self._search,
            relation_service=self._relations,
            graph_port=self._port,
            output_store=self._output_store,
            source=self._source,
        )

        # Build agents. Each gets its per-call completion budget; the client is
        # shared, so a budget must travel with the call, not the client.
        self._ranking = RankingAgent(
            **common,
            model=self._config.ranking.model,
            max_tokens=self._config.ranking.max_tokens,
        )
        self._continuation = ContinuationAgent(
            **common,
            model=self._config.continuation.model,
            max_tokens=self._config.continuation.max_tokens,
        )
        self._evaluation = EvaluationAgent(
            **common,
            model=self._config.evaluation.model,
            max_tokens=self._config.evaluation.max_tokens,
            sandbox=self._sandbox
            or create_execution_backend(config=self._config.sandbox),
            sandbox_config=self._config.sandbox,
            broker_client=self._broker_client,
        )
        self._synthesis = SynthesisAgent(
            **common,
            model=self._config.synthesis.model,
            max_tokens=self._config.synthesis.max_tokens,
            canonical_sink=sink,
            namespace=namespace,
        )

        # Compile workflow graph
        self._graph = build_workflow(
            ranking_agent=self._ranking,
            continuation_agent=self._continuation,
            evaluation_agent=self._evaluation,
            synthesis_agent=self._synthesis,
            checkpointer=self._checkpointer,
        )

    async def rank_candidates(
        self,
        topic_filter: str | None = None,
        status_filter: str | None = None,
        max_problems: int = 20,
        min_confidence: float = 0.3,
    ) -> list[dict]:
        """Run only the ranking step, for a cycle deciding what to start.

        This is the same agent and the same candidate query a workflow uses, so
        the cycle and the workflow cannot disagree about what "top-ranked"
        means. It performs no write and opens no workflow thread.
        """
        state = create_initial_state(
            topic_filter=topic_filter,
            status_filter=status_filter,
            max_problems=max_problems,
            min_confidence=min_confidence,
        )
        result = await self._ranking.run(state)
        return list(result.get("ranked_problems", []))

    def _execution_metadata(
        self,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        """The settings a background Job needs, carried in the run metadata.

        The Job image already has Neo4j, LLM keys and the migration extra, but
        it does not necessarily have the API's graph-source or experiment
        sandbox variables. Persisting them with the run means the Job needs
        only an ``args`` override, never env overrides (and therefore no
        Terraform change to the Job template).
        """
        config = getattr(self, "_config", None)
        source = getattr(self, "_source", "") or (
            getattr(config, "graph_source", "") if config is not None else ""
        )
        sandbox = asdict(config.sandbox) if config is not None else {}
        # ``gcs_endpoint`` is resolved by the process that runs the sandbox.
        # Persisting the API's value would force its (possibly private) endpoint
        # onto a worker Job with different egress; the worker probes its own and
        # falls back to the public endpoint. Bucket/prefix/job/region/project
        # are shared coordinates and are safe to carry.
        sandbox.pop("gcs_endpoint", None)
        execution = {
            "graph_source": source,
            "namespace": getattr(self, "_namespace", "canon"),
            "sandbox": sandbox,
            "params": dict(params),
        }
        # ``execution`` is the shape the worker reads; the same keys are kept at
        # the top level because ``advance_workflow`` and older readers use
        # ``params`` there directly. Writing both means an operator inspecting
        # a run node sees the settings the Job will use.
        return {"execution": execution, **execution}

    def create_workflow(
        self,
        topic_filter: str | None = None,
        status_filter: str | None = None,
        max_problems: int = 20,
        min_confidence: float = 0.3,
        candidate_problem_ids: list[str] | None = None,
        tag: str | None = None,
    ) -> str:
        """Create a run and persist its metadata without running any agent.

        The API starts a workflow by creating the row and dispatching the Job;
        the historical in-request path calls :meth:`advance_workflow` right
        after. Keeping creation separate is what lets ``POST /workflows``
        return before ranking makes its paid LLM calls.
        """
        state = create_initial_state(
            topic_filter=topic_filter,
            status_filter=status_filter,
            max_problems=max_problems,
            min_confidence=min_confidence,
            candidate_problem_ids=candidate_problem_ids,
        )
        run_id = state["run_id"]
        params = {
            "topic_filter": topic_filter,
            "status_filter": status_filter,
            "max_problems": max_problems,
            "min_confidence": min_confidence,
            "candidate_problem_ids": list(candidate_problem_ids or []),
        }
        now = state["created_at"]
        self._workflows[run_id] = {
            "run_id": run_id,
            "status": WorkflowStatus.RUNNING.value,
            "current_step": "ranking",
            "created_at": now,
            "updated_at": now,
            "step_started_at": now,
            "total_steps": 7,
            "completed_steps": 0,
            "error": "",
            "tag": str(tag or ""),
            # Dispatch/execution evidence. Empty until a step is handed off.
            "execution_mode": "",
            "dispatch_phase": "",
            "dispatch_result": "",
            "job_execution": "",
            "job_operation": "",
            "dispatch_error": "",
            "dispatched_at": "",
            "worker_started_at": "",
            "heartbeat_at": "",
            "lease_until": "",
            **self._execution_metadata(params),
        }
        # Persist before the first agent call so a crash leaves a visible row.
        self._persist_metadata(run_id)
        logger.info("created workflow %s", run_id)
        return run_id

    async def start_workflow(
        self,
        topic_filter: str | None = None,
        status_filter: str | None = None,
        max_problems: int = 20,
        min_confidence: float = 0.3,
        candidate_problem_ids: list[str] | None = None,
        tag: str | None = None,
    ) -> str:
        """
        Start a new research workflow and run it to its first interrupt.

        ``candidate_problem_ids`` narrows the ranking step to a cycle's
        selected candidates, so a cycle can offer one problem per workflow
        instead of starting three identical full rankings.

        This is the historical in-request entry point (the cycle and offline
        callers use it). The API uses :meth:`create_workflow` plus
        :meth:`dispatch` so the request can return immediately.
        """
        run_id = self.create_workflow(
            topic_filter=topic_filter,
            status_filter=status_filter,
            max_problems=max_problems,
            min_confidence=min_confidence,
            candidate_problem_ids=candidate_problem_ids,
            tag=tag,
        )
        await self.advance_workflow(run_id)
        return run_id

    async def start_workflow_async(
        self,
        topic_filter: str | None = None,
        status_filter: str | None = None,
        max_problems: int = 20,
        min_confidence: float = 0.3,
        candidate_problem_ids: list[str] | None = None,
        tag: str | None = None,
    ) -> tuple[str, bool]:
        """Create a run, dispatch it, and return ``(run_id, dispatched)``.

        ``dispatched`` is ``False`` when no background execution was started;
        in that case the run was advanced in-request, exactly as before.
        """
        run_id = self.create_workflow(
            topic_filter=topic_filter,
            status_filter=status_filter,
            max_problems=max_problems,
            min_confidence=min_confidence,
            candidate_problem_ids=candidate_problem_ids,
            tag=tag,
        )
        dispatched = await self.dispatch(run_id, phase="start")
        if not dispatched:
            await self.advance_workflow(run_id)
        return run_id, dispatched

    async def dispatch(
        self, run_id: str, *, phase: str, record_message: bool = True
    ) -> bool:
        """Try to hand ``run_id`` to a background Job; never raise in ``auto``.

        Every outcome is persisted on the run metadata (and, when a checkpoint
        exists, appended to the activity log) so a run that never advances can
        always name its dispatch result. A dispatched run deliberately does
        **not** get a ``heartbeat_at`` here: only the worker can prove it
        started. That is what lets the watchdog distinguish "accepted but never
        ran" from "running slowly".

        ``record_message=False`` skips the checkpoint activity-log write. The
        caller uses it when the checkpoint branch must not move (a retry that
        just rewound the graph to the evaluation node); ``_record_message``
        writes a plain state checkpoint, which would otherwise reset that
        branch back to the review gate.
        """
        dispatcher = getattr(self, "_dispatcher", None)
        now = datetime.now(timezone.utc)
        if dispatcher is None:
            outcome = DispatchOutcome(
                dispatched=False,
                result="inline",
                error="no workflow Job dispatcher configured",
            )
        else:
            try:
                raw = dispatcher.dispatch(run_id, phase=phase)
            except Exception as exc:  # noqa: BLE001 - fallback is the safety net
                logger.warning(
                    "workflow %s dispatch failed (%s); falling back to in-request "
                    "execution",
                    run_id,
                    exc,
                )
                outcome = DispatchOutcome(
                    dispatched=False,
                    result="refused" if is_permission_denied(exc) else "failed",
                    error=f"{type(exc).__name__}: {exc}",
                )
            else:
                # A custom dispatcher may still return a bool (the historical
                # contract); normalise it rather than rejecting it.
                outcome = (
                    raw
                    if isinstance(raw, DispatchOutcome)
                    else DispatchOutcome(dispatched=bool(raw))
                )

        meta = self._merge_metadata(run_id)
        meta["dispatch_phase"] = phase
        meta["dispatch_result"] = outcome.result
        meta["job_execution"] = outcome.execution
        # ``run_job`` returns the long-running Operation name. Keep it beside
        # the execution name so a later sweep can resolve the Execution the
        # operation created without treating the operation as an execution.
        meta["job_operation"] = outcome.execution
        meta["dispatch_error"] = outcome.error
        meta["dispatched_at"] = now.isoformat()
        meta["updated_at"] = now.isoformat()
        if outcome.dispatched:
            meta["execution_mode"] = "job"
            # Dispatch is not a worker heartbeat.
            meta["heartbeat_at"] = ""
            meta["worker_started_at"] = ""
            meta["lease_until"] = (
                now + timedelta(seconds=_lease_seconds())
            ).isoformat()
        else:
            meta["execution_mode"] = "in_request"
            meta["lease_until"] = ""
            meta["worker_started_at"] = ""
        self._persist_metadata(run_id)

        if not record_message:
            return outcome.dispatched
        if outcome.dispatched:
            await self._record_message(
                run_id,
                f"Dispatched step to Job {outcome.execution or '<unknown execution>'}",
            )
        else:
            reason = outcome.error or outcome.result
            await self._record_message(
                run_id,
                f"Job dispatch {outcome.result} ({reason}): running in request",
            )
        return outcome.dispatched

    async def _record_message(self, run_id: str, content: str) -> None:
        """Append a dispatcher line to the run's activity log (best effort).

        The metadata already carries the dispatch result; this only makes it
        visible in the same ``messages`` list the agents write to. A run with no
        checkpoint yet (a freshly created start) has nothing to attach to and is
        skipped; its dispatch result still lives in the metadata.
        """
        thread_config = {"configurable": {"thread_id": run_id}}
        try:
            snapshot = await self._graph.aget_state(thread_config)
            state = dict(snapshot.values)
            if not state:
                return
            state = add_message(state, "dispatcher", content)
            await self._graph.aupdate_state(thread_config, state)
        except Exception:  # noqa: BLE001 - a log line must never fail a dispatch
            logger.warning("could not record dispatch message for %s", run_id)

    # -- run metadata persistence ------------------------------------------
    #
    # The list/detail metadata used to live only in ``self._workflows``, so a
    # restart (or a second Cloud Run instance) listed no workflows even though
    # the durable checkpoints were still there. It is now written beside the
    # checkpoints through the same store, which is what lets any instance list
    # and resume a run another instance started.

    def _run_store(self) -> Any | None:
        """The durable saver if it can persist run metadata, else ``None``."""
        saver = getattr(self, "_checkpointer", None)
        if callable(getattr(saver, "save_run", None)) and callable(
            getattr(saver, "list_runs", None)
        ):
            return saver
        return None

    def _persist_metadata(self, run_id: str) -> None:
        """Persist metadata with a compare-and-set on its durable revision.

        If another process wrote a newer row, this process replays only the
        fields it actually changed (its delta against the last durable snapshot
        it saw) onto that newer row. It never writes a whole stale copy over a
        newer one.
        """
        store = self._run_store()
        meta = self._workflows.get(run_id)
        if store is None or meta is None:
            return
        expected = self._run_revisions.get(run_id)
        try:
            revision = store.save_run(
                run_id, dict(meta), expected_revision=expected
            )
        except CheckpointConflictError:
            durable = self._load_metadata(run_id) or {}
            baseline = self._run_baselines.get(run_id, {})
            changes = {
                key: value
                for key, value in meta.items()
                if baseline.get(key) != value
            }
            removed = [key for key in baseline if key not in meta]
            merged = {**durable, **changes}
            for key in removed:
                merged.pop(key, None)
            merged.setdefault("run_id", run_id)
            try:
                revision = store.save_run(
                    run_id,
                    merged,
                    expected_revision=self._run_revisions.get(run_id),
                )
            except CheckpointConflictError:
                # The row moved again. Keeping the stored copy is the only
                # honest outcome; a later read will surface it.
                logger.warning(
                    "metadata for %s changed concurrently; keeping the stored copy",
                    run_id,
                )
                self._workflows[run_id] = dict(durable)
                self._run_baselines[run_id] = dict(durable)
                return
            self._workflows[run_id] = merged
            meta = merged
        except Exception:  # noqa: BLE001 - metadata write must not break a run
            logger.warning("could not persist metadata for %s", run_id)
            return
        self._run_revisions[run_id] = int(revision)
        self._run_baselines[run_id] = dict(meta)

    def _load_metadata(self, run_id: str) -> dict | None:
        store = self._run_store()
        if store is None:
            return None
        try:
            metadata = store.load_run(run_id)
            revision = getattr(store, "run_revision", None)
            if callable(revision) and metadata is not None:
                self._run_revisions[run_id] = int(revision(run_id) or 0)
            return metadata
        except Exception:  # noqa: BLE001 - a store read is best effort
            logger.warning("could not load metadata for %s", run_id)
            return None

    def _list_metadata(self) -> list[dict]:
        store = self._run_store()
        if store is None:
            return []
        try:
            return list(store.list_runs())
        except Exception:  # noqa: BLE001 - a store listing is best effort
            logger.warning("could not list durable run metadata")
            return []

    def _cas_update_metadata(self, run_id: str, mutate: Any) -> bool:
        """Apply ``mutate`` under a strict revision compare-and-set.

        ``mutate`` receives a fresh copy of the durable metadata and returns the
        new mapping, or ``None`` to decline because the stored row no longer
        matches the state the caller intended to change. On a lost race the row
        is re-read and ``mutate`` is offered the newer copy again, so two
        writers (the API watchdog and the dispatched worker) can never clobber
        each other's decision with a stale whole-row write.

        Returns ``True`` when a write landed (or, with no durable store, when
        the in-process copy was updated), and ``False`` when the mutation was
        declined or the store kept moving.
        """
        store = self._run_store()
        if store is None:
            local = self._workflows.get(run_id)
            if local is None:
                return False
            updated = mutate(dict(local))
            if updated is None:
                return False
            self._workflows[run_id] = dict(updated)
            return True
        for _ in range(5):
            durable = self._load_metadata(run_id)
            if durable is None:
                return False
            revision = self._run_revisions.get(run_id, 0)
            updated = mutate(dict(durable))
            if updated is None:
                # Adopt the row the mutation declined against so this process
                # does not keep serving its older copy.
                self._workflows[run_id] = dict(durable)
                self._run_baselines[run_id] = dict(durable)
                return False
            updated.setdefault("run_id", run_id)
            try:
                new_revision = store.save_run(
                    run_id, updated, expected_revision=revision
                )
            except CheckpointConflictError:
                # The row moved between the read and the write. Re-read and
                # let the mutation re-decide against the newer state.
                continue
            except Exception:  # noqa: BLE001 - a metadata write must not crash a run
                logger.warning("could not persist metadata for %s", run_id)
                return False
            self._run_revisions[run_id] = int(new_revision)
            self._workflows[run_id] = dict(updated)
            self._run_baselines[run_id] = dict(updated)
            return True
        logger.warning(
            "metadata for %s kept changing during a compare-and-set; leaving it "
            "to the next read",
            run_id,
        )
        return False

    def _dispatched_execution_evidence(
        self, job_execution: str, job_operation: str = ""
    ) -> _DispatchExecutionEvidence:
        """Read the Run operation / Execution named on a dispatched run.

        ``POST .../jobs/<job>:run`` returns a **long-running Operation**, not an
        Execution. #173 taught the sandbox to poll the operation's ``done`` and
        resolve its ``response`` Execution; this reuses those helpers for the
        watchdog. Reading an operation name as if it were an Execution is why a
        dispatch whose operation had already failed (or whose execution had
        already failed) was never detected until the hard ceiling.

        Prefers the persisted ``job_operation`` (the operation is the only thing
        known at dispatch time); falls back to ``job_execution`` for legacy rows
        that stored the operation name there. An operation that is not ``done``
        is still starting; one that is ``done`` with an ``error`` is a terminal
        dispatch failure; one that is ``done`` with a response names the
        Execution, which is then read and judged. Whatever the read yields is
        returned as evidence, never raised: the watchdog still has the
        time-based bound when the API is unavailable.
        """
        execution_name = str(job_execution or "").strip()
        operation_name = str(job_operation or "").strip()
        target = operation_name or execution_name
        if not target:
            return _DispatchExecutionEvidence()

        dispatcher = getattr(self, "_dispatcher", None)
        client = getattr(dispatcher, "_run_client", None)
        getter = getattr(client, "get_execution", None)
        if not callable(getter):
            return _DispatchExecutionEvidence(
                execution=execution_name, operation=operation_name
            )

        def _read(name: str) -> dict | None:
            try:
                return getter(name)
            except Exception as exc:  # noqa: BLE001 - a read failure is not a failure
                logger.info(
                    "could not read dispatched resource %s (%s); falling back "
                    "to the time-based dispatch bound",
                    name,
                    exc,
                )
                return None

        evidence = _DispatchExecutionEvidence(
            execution=execution_name, operation=operation_name
        )
        current = _read(target)
        if current is None:
            return evidence

        if is_operation(current):
            name = current.get("name")
            if isinstance(name, str) and name:
                evidence.operation = name
            if not current.get("done"):
                # The platform has not finished creating the execution yet.
                evidence.terminal = False
                return evidence
            if current.get("error"):
                evidence.terminal = True
                evidence.error = str(ExecutionOperationError(current))
                return evidence
            resolved = operation_execution_name(current)
            if not resolved:
                # Done without an execution and without an error object: this
                # is still a failed start, not a running worker.
                evidence.terminal = True
                evidence.error = str(ExecutionOperationError(current))
                return evidence
            evidence.execution = resolved
            current = _read(resolved)
            if current is None:
                # The operation created the execution but we cannot read it;
                # the time-based bound still applies.
                return evidence

        evidence.terminal = is_execution_terminal(current)
        name = current.get("name")
        if isinstance(name, str) and name and not is_operation(current):
            evidence.execution = name
        return evidence

    def _merge_metadata(self, run_id: str) -> dict:
        """Merge the in-process and durable copies into one authoritative dict.

        A run may be advanced by a **different process** (the Cloud Run Job),
        so the durable copy carries the worker's heartbeat, status and current
        step. Every mutation persists synchronously, so the stored row is never
        older than this process's copy; letting the local copy win (even for an
        in-request run) is what let the API keep serving a gate the worker had
        already left. The durable copy is therefore the base for every read.
        """
        local = self._workflows.get(run_id)
        durable = self._load_metadata(run_id)
        if local is None:
            merged = dict(durable or {"run_id": run_id})
        elif durable is None:
            merged = dict(local)
        else:
            merged = {**local, **durable}
            merged.setdefault("run_id", run_id)
        if durable is not None:
            # Remember the durable row this process is reasoning from, so a
            # lost compare-and-set can replay only this process's changes.
            self._run_baselines[run_id] = dict(durable)
        self._workflows[run_id] = merged
        return merged

    def _metadata(self, run_id: str) -> dict:
        """The current metadata for a run (see :meth:`_merge_metadata`)."""
        return self._merge_metadata(run_id)

    @staticmethod
    def _present_state(values: Any, snapshot: Any) -> ResearchState:
        """Present the pending gate as the current step.

        LangGraph interrupts *before* a passthrough gate node, so the raw
        checkpoint still names the agent that just ran. A reader asking "where
        is this run?" needs the gate it is waiting at, and ``waiting_checkpoint``
        rather than the agent's ``running``. The raw checkpoint is untouched;
        the next agent resumes from it normally.
        """
        state = dict(values)
        next_nodes = tuple(getattr(snapshot, "next", ()) or ())
        if (
            next_nodes
            and next_nodes[0] in _GATE_STEPS
            and state.get("status") not in _TERMINAL_STATUSES
        ):
            state["current_step"] = next_nodes[0]
            state["status"] = WorkflowStatus.WAITING_CHECKPOINT.value
        return state

    @staticmethod
    def _gate_from_snapshot(snapshot: Any) -> str | None:
        next_nodes = tuple(getattr(snapshot, "next", ()) or ())
        if next_nodes and next_nodes[0] in _GATE_STEPS:
            return str(next_nodes[0])
        return None

    def _pending_gate(self, snapshot: Any, meta: Mapping[str, Any]) -> str | None:
        """The gate the durable state is actually waiting at, if any.

        A dispatched step has consumed the previous gate's decision, so a run
        that is ``running`` has no pending gate even while the raw checkpoint
        still names the gate it was resumed from. A terminal run has none
        either. Presenting the gate from fresh durable state is what makes a
        stale decision (409) possible instead of applying it to old state.
        """
        values = dict(getattr(snapshot, "values", {}) or {})
        if not values:
            return None
        status = str(meta.get("status") or "")
        if status in _TERMINAL_STATUSES or status == WorkflowStatus.RUNNING.value:
            return None
        gate = self._gate_from_snapshot(snapshot)
        step = str(meta.get("current_step") or "")
        if step in _GATE_STEPS and gate and step != gate:
            # Metadata is authoritative for a job-owned run; name the gate the
            # store says it is waiting at.
            return step
        return gate or (step if step in _GATE_STEPS else None)

    async def get_pending_gate(self, run_id: str) -> str | None:
        """The gate this run is waiting at in the durable state, if any."""
        self._require_workflow(run_id)
        thread_config = {"configurable": {"thread_id": run_id}}
        snapshot = await self._graph.aget_state(thread_config)
        return self._pending_gate(snapshot, self._merge_metadata(run_id))

    def has_workflow(self, run_id: str) -> bool:
        """Return whether ``run_id`` names a known workflow.

        A workflow is known if this process started it, **or** if the
        checkpointer has a durable checkpoint for it. The second case is what
        lets a different process (the API after a restart, or a scheduled
        cycle) find and resume a workflow that stopped at a gate days ago.

        ``MemorySaver.aget_state`` returns an empty snapshot for an unknown
        thread instead of raising, so callers that need to distinguish "not
        found" from "present" must consult the tracked set or the checkpoint
        store explicitly.
        """
        if run_id in self._workflows:
            return True
        checker = getattr(getattr(self, "_checkpointer", None), "has_thread", None)
        if checker is not None:
            try:
                if checker(run_id):
                    return True
            except Exception:  # noqa: BLE001 - a store failure must not look like "found"
                logger.warning("could not check durable checkpoint for %s", run_id)
        # A run that failed before its first checkpoint has metadata only.
        return self._load_metadata(run_id) is not None

    def _require_workflow(self, run_id: str) -> None:
        """Raise ``KeyError`` if ``run_id`` is not a tracked workflow.

        The API maps ``KeyError`` to HTTP 404; anything else is a genuine
        500. Without this guard an unknown id resolves to an empty state and
        the API answered 200 (issue #76).
        """
        if not self.has_workflow(run_id):
            raise KeyError(f"Workflow {run_id} not found")

    @staticmethod
    def _next_step(checkpoint_type: CheckpointType) -> str:
        """The agent step that runs after a gate decision."""
        return {
            CheckpointType.SELECT_PROBLEM: "continuation",
            CheckpointType.APPROVE_PROPOSAL: "evaluation",
            CheckpointType.REVIEW_EVALUATION: "synthesis",
        }[checkpoint_type]

    async def apply_checkpoint_decision(
        self,
        run_id: str,
        checkpoint_type: CheckpointType,
        decision: CheckpointDecision,
        feedback: str = "",
        edited_data: dict[str, Any] | None = None,
    ) -> ResearchState:
        """Persist a gate decision without running the following agent.

        This is the durable half of a resume: the human decision is recorded in
        the LangGraph checkpoint before the endpoint answers, so the Job (or
        the fallback in-request path) only has to continue the graph.
        """
        self._require_workflow(run_id)
        thread_config = {"configurable": {"thread_id": run_id}}
        # ``aget_state`` goes through the durable saver, which reloads a thread
        # another process advanced. The gate check below is therefore against
        # the durable state, not a stale in-memory checkpoint.
        current_state = await self._graph.aget_state(thread_config)
        meta = self._merge_metadata(run_id)
        requested_gate = checkpoint_type.value
        pending_gate = self._pending_gate(current_state, meta)
        if pending_gate != requested_gate:
            raise GateMismatchError(run_id, requested_gate, pending_gate)
        state = dict(current_state.values)
        state = CheckpointManager.apply_decision(
            state,
            checkpoint_type=checkpoint_type,
            decision=decision,
            feedback=feedback,
            edited_data=edited_data,
        )
        await self._graph.aupdate_state(thread_config, state)

        now = datetime.now(timezone.utc).isoformat()
        next_step = self._next_step(checkpoint_type)
        meta = self._merge_metadata(run_id)
        meta["current_step"] = next_step
        meta["step_started_at"] = now
        meta["updated_at"] = now
        # A new decision starts a new step: clear the previous dispatch evidence
        # so a stale "dispatched" never describes this decision.
        meta["execution_mode"] = ""
        meta["dispatch_result"] = ""
        meta["job_execution"] = ""
        meta["job_operation"] = ""
        meta["dispatch_error"] = ""
        meta["dispatched_at"] = ""
        meta["worker_started_at"] = ""
        meta["heartbeat_at"] = ""
        if decision == CheckpointDecision.REJECT:
            meta["status"] = WorkflowStatus.REJECTED.value
            meta["lease_until"] = ""
        else:
            meta["status"] = WorkflowStatus.RUNNING.value
        self._persist_metadata(run_id)

        presented = dict(state)
        presented["current_step"] = next_step
        presented["status"] = meta["status"]
        presented["updated_at"] = now
        # A rejection still lets the graph run (to close the thread) but the
        # routing function sends it to END; present it as rejected meanwhile.
        if decision == CheckpointDecision.REJECT:
            presented["status"] = WorkflowStatus.REJECTED.value
        return presented

    async def submit_checkpoint(
        self,
        run_id: str,
        checkpoint_type: CheckpointType,
        decision: CheckpointDecision,
        feedback: str = "",
        edited_data: dict[str, Any] | None = None,
    ) -> tuple[ResearchState, bool]:
        """Apply a decision, then dispatch or run the next step.

        Returns ``(state, dispatched)``. When ``dispatched`` is true the
        following agent has not run yet; the caller should return immediately
        and let the worker update the run.
        """
        state = await self.apply_checkpoint_decision(
            run_id,
            checkpoint_type,
            decision,
            feedback,
            edited_data,
        )
        # A rejection needs the graph to run once to close the thread, but it
        # does no paid work; run that in-request even in Job mode.
        dispatched = False
        if decision != CheckpointDecision.REJECT:
            dispatched = await self.dispatch(run_id, phase="resume")
        if not dispatched:
            await self.advance_workflow(run_id)
            return await self.get_state(run_id), False
        return state, True

    async def retry_evaluation(self, run_id: str) -> tuple[ResearchState, bool]:
        """Re-run evaluation from the already-approved proposal.

        The review gate offers this only for an infrastructure failure: the
        proposal is still approved, earlier steps (ranking/continuation) are
        untouched, and the graph resumes at the evaluation node. It never
        re-runs a scientific result a human already reviewed.
        """
        self._require_workflow(run_id)
        thread_config = {"configurable": {"thread_id": run_id}}
        current_state = await self._graph.aget_state(thread_config)
        meta = self._merge_metadata(run_id)
        pending_gate = self._pending_gate(current_state, meta)
        if pending_gate != CheckpointType.REVIEW_EVALUATION.value:
            raise GateMismatchError(run_id, "retry_evaluation", pending_gate)
        state = dict(current_state.values)
        if not state.get("proposal") or not state.get("proposal_approved"):
            raise ValueError(
                "cannot retry evaluation without an approved proposal"
            )
        retry_state = add_message(
            {
                **state,
                "evaluation_result": None,
                "evaluation_approved": False,
                "current_step": "evaluation",
                "status": WorkflowStatus.RUNNING.value,
            },
            "dispatcher",
            "Retrying evaluation after an infrastructure failure",
        )
        # ``as_node='approve_proposal'`` makes the graph resume at evaluation
        # (its approved-proposal route), leaving the ranking/continuation
        # checkpoints intact instead of replaying them. This must be the last
        # checkpoint write before the step runs: a plain ``aupdate_state`` after
        # it would reset the branch back to ``review_evaluation``.
        await self._graph.aupdate_state(
            thread_config, retry_state, as_node="approve_proposal"
        )

        now = datetime.now(timezone.utc).isoformat()
        meta = self._merge_metadata(run_id)
        meta["current_step"] = "evaluation"
        meta["step_started_at"] = now
        meta["updated_at"] = now
        meta["status"] = WorkflowStatus.RUNNING.value
        # Re-evaluation is a fresh step: clear the previous dispatch evidence.
        meta["execution_mode"] = ""
        meta["dispatch_result"] = ""
        meta["job_execution"] = ""
        meta["job_operation"] = ""
        meta["dispatch_error"] = ""
        meta["dispatched_at"] = ""
        meta["worker_started_at"] = ""
        meta["heartbeat_at"] = ""
        self._persist_metadata(run_id)

        dispatched = await self.dispatch(
            run_id, phase="resume", record_message=False
        )
        if not dispatched:
            await self.advance_workflow(run_id)
            return await self.get_state(run_id), False
        presented = dict(retry_state)
        presented["updated_at"] = now
        return presented, True

    async def retry_step(self, run_id: str) -> tuple[ResearchState, bool]:
        """Retry the step a dispatch/worker failure interrupted.

        A run failed because its worker never started (or died) is recoverable:
        the gate decision is already persisted in the checkpoint and no paid
        work ran. This rewinds the graph to the saved decision's resume route so
        the *same* agent step runs again without re-asking the human gate,
        clears only that recoverable failure, and dispatches it. A run that
        failed for a real error is refused; retrying it would hide the bug.

        Covers ``start`` (ranking), ``select_problem`` (continuation),
        ``approve_proposal`` (evaluation) and ``review-approve`` (synthesis).
        Returns ``(state, dispatched)`` like :meth:`submit_checkpoint`.
        """
        self._require_workflow(run_id)
        thread_config = {"configurable": {"thread_id": run_id}}
        current_state = await self._graph.aget_state(thread_config)
        meta = self._merge_metadata(run_id)
        status = str(meta.get("status") or "")
        failure_kind = str(meta.get("failure_kind") or "")
        if (
            status != WorkflowStatus.FAILED.value
            or failure_kind not in RETRYABLE_FAILURE_KINDS
        ):
            raise ValueError(
                "this run did not fail for a retryable dispatch/worker reason "
                f"(status={status or 'unknown'}, "
                f"failure_kind={failure_kind or 'none'})"
            )
        step = str(meta.get("current_step") or "")
        state = dict(current_state.values)
        predecessor = _RETRY_PREDECESSOR.get(step)
        if predecessor is not None and state:
            # ``as_node`` makes the update look like the gate's own output, so
            # the graph's next node is the step the saved decision chose and the
            # gate is not presented again.
            retry_state = {
                **state,
                "status": WorkflowStatus.RUNNING.value,
                "errors": [],
            }
            await self._graph.aupdate_state(
                thread_config, retry_state, as_node=predecessor
            )
            state = retry_state
        else:
            # ``ranking`` (start) has no predecessor gate; a plain advance
            # resumes at the entry/next node. A fresh run has no checkpoint yet.
            state = {
                **state,
                "status": WorkflowStatus.RUNNING.value,
                "errors": [],
            }

        now = datetime.now(timezone.utc).isoformat()
        retried_step = step or "ranking"

        def _mutate(meta: dict) -> dict | None:
            if str(meta.get("status") or "") != WorkflowStatus.FAILED.value:
                return None
            if str(meta.get("failure_kind") or "") not in RETRYABLE_FAILURE_KINDS:
                return None
            meta["status"] = WorkflowStatus.RUNNING.value
            meta["current_step"] = retried_step
            meta["failure_kind"] = ""
            meta["retryable"] = False
            meta["error"] = ""
            meta["step_started_at"] = now
            meta["updated_at"] = now
            # A retry is a fresh step: clear the previous dispatch evidence and
            # latency so it never describes this attempt.
            meta["execution_mode"] = ""
            meta["dispatch_result"] = ""
            meta["job_execution"] = ""
            meta["job_operation"] = ""
            meta["dispatch_error"] = ""
            meta["dispatched_at"] = ""
            meta["worker_started_at"] = ""
            meta["heartbeat_at"] = ""
            meta["lease_until"] = ""
            meta.pop("dispatch_latency_seconds", None)
            meta.pop("dispatch_latency_logged", None)
            return meta

        if not self._cas_update_metadata(run_id, _mutate):
            raise ValueError("the run changed before the retry could start")

        phase = "start" if retried_step == "ranking" else "resume"
        dispatched = await self.dispatch(run_id, phase=phase)
        state["current_step"] = retried_step
        state["updated_at"] = now
        if not dispatched:
            await self.advance_workflow(run_id)
            return await self.get_state(run_id), False
        return state, True

    async def resume_workflow(
        self,
        run_id: str,
        checkpoint_type: CheckpointType,
        decision: CheckpointDecision,
        feedback: str = "",
        edited_data: dict[str, Any] | None = None,
    ) -> ResearchState:
        """
        Resume a workflow after a human checkpoint decision and wait for it.

        This is the historical in-request entry point (the cycle and offline
        callers use it). The API uses :meth:`submit_checkpoint` instead.
        """
        state, _ = await self.submit_checkpoint(
            run_id,
            checkpoint_type,
            decision,
            feedback,
            edited_data,
        )
        return state

    def _touch_running(
        self, run_id: str, *, current_step: str | None = None, execution: str = ""
    ) -> bool:
        """Mark a run running, extend its lease, and clear a watchdog failure.

        The first heartbeat in a process is also the proof that a worker
        actually started (dispatch itself must not claim that). If the watchdog
        already failed this run because no worker had started, a late worker
        wins: clearing that specific, recoverable failure is the whole point of
        keeping it distinct from a real error. The clear is a compare-and-set
        so it cannot race a fresh watchdog write.

        Returns whether the mutation landed. A worker whose execution identity
        is a genuinely different attempt is declined (``False``).
        """
        now = datetime.now(timezone.utc)
        execution = str(execution or "")

        def _mutate(meta: dict) -> dict | None:
            if not _worker_owns_run(meta, execution):
                # A worker from a superseded execution (a retry started a new
                # attempt) must not mutate the current attempt's state.
                return None
            status = str(meta.get("status") or "")
            if (
                status == WorkflowStatus.FAILED.value
                and str(meta.get("failure_kind") or "")
                == FAILURE_KIND_DISPATCH_WATCHDOG
            ):
                meta["failure_kind"] = ""
                meta["retryable"] = False
                meta["error"] = ""
                logger.warning(
                    "late worker for workflow %s cleared the dispatch watchdog "
                    "failure and is continuing",
                    run_id,
                )
            meta["status"] = WorkflowStatus.RUNNING.value
            if not meta.get("worker_started_at"):
                meta["worker_started_at"] = now.isoformat()
            if current_step:
                meta["current_step"] = current_step
                meta["step_started_at"] = now.isoformat()
            meta["heartbeat_at"] = now.isoformat()
            meta["lease_until"] = (
                now + timedelta(seconds=_lease_seconds())
            ).isoformat()
            meta["updated_at"] = now.isoformat()
            return meta

        return self._cas_update_metadata(run_id, _mutate)

    def record_worker_start(self, run_id: str, *, execution: str = "") -> None:
        """Write the worker-started heartbeat before any agent work.

        A Cloud Run Job calls this as its first action. It is what distinguishes
        "the platform accepted the execution but the entrypoint never loaded the
        run" from "the worker is alive and working"; the watchdog fails the
        former by name after the configured bound. It also records the
        dispatch-to-worker-start latency for this step.
        """
        self._touch_running(run_id, execution=execution)
        now = datetime.now(timezone.utc)

        def _mutate(meta: dict) -> dict | None:
            if not _worker_owns_run(meta, execution):
                # This worker belongs to a superseded attempt; never let it
                # overwrite the current attempt's execution record.
                return None
            if execution:
                meta["job_execution"] = str(execution)
            dispatched = _parse_timestamp(meta.get("dispatched_at"))
            if dispatched is not None and meta.get("worker_started_at"):
                latency = max(0.0, (now - dispatched).total_seconds())
                meta["dispatch_latency_seconds"] = round(latency, 3)
                meta["worker_start_step"] = str(meta.get("current_step") or "")
                # The activity-log line is written by ``advance_workflow`` once
                # the step finishes; flag it as not yet logged.
                meta["dispatch_latency_logged"] = False
                logger.info(
                    "workflow %s worker started %.1fs after dispatch (step %s, "
                    "execution %s)",
                    run_id,
                    latency,
                    meta.get("worker_start_step") or "<unknown>",
                    execution or "<in-request>",
                )
            return meta

        self._cas_update_metadata(run_id, _mutate)
        logger.info(
            "workflow %s worker started (%s)", run_id, execution or "in-request"
        )

    async def _log_dispatch_latency(self, run_id: str) -> None:
        """Append the dispatch-to-worker-start latency to the activity log."""
        meta = self._merge_metadata(run_id)
        latency = meta.get("dispatch_latency_seconds")
        if latency is None or meta.get("dispatch_latency_logged"):
            return
        step = str(meta.get("worker_start_step") or meta.get("current_step") or "")
        line = f"Worker started {float(latency):.1f}s after dispatch"
        if step:
            line += f" (step {step})"
        await self._record_message(run_id, line)
        meta["dispatch_latency_logged"] = True
        self._persist_metadata(run_id)

    def _clear_lease(self, run_id: str) -> None:
        meta = self._workflows.get(run_id)
        if meta is None:
            return
        meta["lease_until"] = ""
        self._persist_metadata(run_id)

    async def _heartbeat_until(self, run_id: str, done: asyncio.Event) -> None:
        """Extend the run's lease while the worker is alive."""
        interval = _heartbeat_seconds()
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                pass
            try:
                await asyncio.to_thread(self._touch_running, run_id)
            except Exception:  # noqa: BLE001 - a heartbeat is best effort
                logger.warning("could not heartbeat workflow %s", run_id)

    async def advance_workflow(self, run_id: str) -> ResearchState:
        """Continue a run to its next gate or terminal state.

        This is the worker entry point for both a newly created run (start) and
        a decision that has already been applied to the checkpoint (resume).
        It updates the heartbeat/lease while it runs, so another process can
        distinguish a slow execution from a dead one.
        """
        self._require_workflow(run_id)
        thread_config = {"configurable": {"thread_id": run_id}}
        meta = self._merge_metadata(run_id)
        if meta.get("status") in _TERMINAL_STATUSES and not meta.get("params"):
            return await self.get_state(run_id)

        current_step = str(meta.get("current_step") or "ranking")
        self._touch_running(run_id, current_step=current_step)

        snapshot = await self._graph.aget_state(thread_config)
        values = dict(snapshot.values)
        invoke_input: ResearchState | None
        if values:
            invoke_input = None
        else:
            params = dict(meta.get("params") or {})
            state = create_initial_state(
                topic_filter=params.get("topic_filter"),
                status_filter=params.get("status_filter"),
                max_problems=int(params.get("max_problems", 20)),
                min_confidence=float(params.get("min_confidence", 0.3)),
                candidate_problem_ids=params.get("candidate_problem_ids") or None,
            )
            # Keep the id the API returned before the Job started.
            state["run_id"] = run_id
            state["trace_id"] = run_id
            state["created_at"] = str(meta.get("created_at") or state["created_at"])
            state["updated_at"] = state["created_at"]
            state["status"] = WorkflowStatus.RUNNING.value
            state["current_step"] = "ranking"
            invoke_input = state

        done = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat_until(run_id, done))
        failure: Exception | None = None
        try:
            await self._graph.ainvoke(invoke_input, config=thread_config)
        except Exception as exc:  # noqa: BLE001 - surfaced as a failed run
            failure = exc
        finally:
            # Stop heartbeats before writing the final status, or a late beat
            # could overwrite ``waiting_checkpoint``/``failed`` with ``running``.
            done.set()
            try:
                await heartbeat
            except Exception:  # noqa: BLE001 - never let cleanup mask a result
                logger.warning("heartbeat task for %s ended badly", run_id)
        if failure is not None:
            if isinstance(failure, WorkflowConflictError):
                # Another process advanced this thread past the copy this
                # worker was about to write. Its state is newer and valid, so
                # do not manufacture a failure (and do not clear a lease this
                # process no longer owns).
                logger.warning(
                    "workflow %s was advanced by another process; reloading",
                    run_id,
                )
                return await self.get_state(run_id)
            logger.error(
                "workflow %s failed while advancing",
                run_id,
                exc_info=(
                    type(failure),
                    failure,
                    failure.__traceback__,
                ),
            )
            await self._mark_failed(
                run_id,
                thread_config,
                f"{type(failure).__name__}: {failure}",
            )
        else:
            await self._sync_metadata(run_id, thread_config)
        try:
            await self._log_dispatch_latency(run_id)
        except Exception:  # noqa: BLE001 - a latency line must not fail a run
            logger.warning("could not log dispatch latency for %s", run_id)
        self._clear_lease(run_id)
        return await self.get_state(run_id)

    async def expire_stale_leases(self) -> list[str]:
        """Close runs that can no longer be making progress.

        Two independent bounds are enforced here, both on the read/list path:

        * **A dispatched step whose worker never started.** Dispatch only proves
          Cloud Run accepted the request. If no worker heartbeat arrives within
          ``WORKFLOW_DISPATCH_WATCHDOG_SECONDS`` (default 120 s), the run is
          failed with the dispatch result, Job execution name and error text in
          the reason. This is the case that used to look like an eternal
          ``waiting_checkpoint`` with a consumed decision.
        * **A worker that started and then stopped heartbeating.** A Job
          execution that is killed (platform timeout, OOM, deletion) cannot
          write its own failure, so the lease is the only evidence it is gone.
        """
        # One metadata snapshot drives both sweeps. Reading each run's row
        # again with ``_metadata`` made the list path O(N) store round trips
        # (and the list endpoint called this once per run); the snapshot keeps
        # it to one list query, with a write only for a run that actually
        # expires.
        snapshot = self._metadata_snapshot()
        now = datetime.now(timezone.utc)
        await self._expire_stalled_dispatches_from(snapshot, now)
        expired = await self._expire_leases_from(snapshot, now)
        return expired

    async def sweep_and_list_workflows(self) -> list[dict]:
        """Close dead runs and return the list from **one** metadata query.

        This is the list endpoint's read. The old path expired leases (one
        list) and then called ``get_status`` per run (a metadata read plus a
        checkpoint load each), which is why GET /api/agents/workflows took
        15-25 s.
        """
        started = time.perf_counter()
        try:
            raw = self._list_metadata()
        except Exception:  # noqa: BLE001 - a listing failure is best effort
            logger.warning("could not list durable run metadata")
            raw = []
        merged = self._merge_snapshot(raw)
        snapshot = {
            str(meta["run_id"]): meta for meta in merged if meta.get("run_id")
        }
        now = datetime.now(timezone.utc)
        stalled = await self._expire_stalled_dispatches_from(snapshot, now)
        expired = await self._expire_leases_from(snapshot, now)
        # ``_mark_failed`` updates this process's copy. Fold those rows into
        # the (pre-expiry) listing so a job-owned run closed here is not
        # masked by its stale durable status in the merge below.
        closed = set(stalled) | set(expired)
        if closed:
            by_id = {str(m.get("run_id")): m for m in raw}
            for run_id in closed:
                local = self._workflows.get(run_id)
                if local is not None:
                    by_id[run_id] = dict(local)
            raw = list(by_id.values())
        rows = self._merge_snapshot(raw)
        logger.info(
            "workflow list: %d run(s) from one metadata query in %.0f ms",
            len(rows),
            (time.perf_counter() - started) * 1000,
        )
        return rows

    async def _expire_leases_from(
        self, snapshot: Mapping[str, dict], now: datetime
    ) -> list[str]:
        expired: list[str] = []
        for run_id, meta in snapshot.items():
            if meta.get("status") != WorkflowStatus.RUNNING.value:
                continue
            # A lease only exists once a worker has started and extends it. A
            # dispatched run whose worker never started has no owner to lose;
            # the dispatch watchdog (not this lease) governs that wait, so it
            # can stay alive while the execution is still starting.
            if not meta.get("worker_started_at"):
                continue
            lease = str(meta.get("lease_until") or "")
            if not lease:
                continue
            deadline = _parse_timestamp(lease)
            if deadline is None or deadline > now:
                continue
            await self._mark_failed(
                run_id,
                {"configurable": {"thread_id": run_id}},
                "background execution lease expired: the worker stopped "
                "heartbeating (crashed, killed or out of time)",
                failure_kind=FAILURE_KIND_WORKER_LOST,
            )
            expired.append(run_id)
        if expired:
            logger.warning("closed %d expired workflow run(s): %s", len(expired), expired)
        return expired

    def _metadata_snapshot(self) -> dict[str, dict]:
        """One durable-metadata read for a sweep (no per-run round trips)."""
        return {
            str(meta["run_id"]): meta
            for meta in self.list_workflows()
            if meta.get("run_id")
        }

    async def expire_stalled_dispatches(self) -> list[str]:
        """Fail runs whose decision was applied but no worker ever started.

        Uses ``worker_started_at`` (written by the Job as its first action) and
        ``heartbeat_at``. Dispatch writes neither, so an accepted-but-dead
        execution is visible instead of being mistaken for a slow worker.
        """
        snapshot = self._metadata_snapshot()
        return await self._expire_stalled_dispatches_from(
            snapshot, datetime.now(timezone.utc)
        )

    async def _expire_stalled_dispatches_from(
        self, snapshot: Mapping[str, dict], now: datetime
    ) -> list[str]:
        threshold = _dispatch_watchdog_seconds()
        ceiling = _dispatch_hard_ceiling_seconds()
        stalled: list[str] = []
        for run_id, meta in snapshot.items():
            if meta.get("status") != WorkflowStatus.RUNNING.value:
                continue
            reference = (
                _parse_timestamp(meta.get("dispatched_at"))
                or _parse_timestamp(meta.get("step_started_at"))
                or _parse_timestamp(meta.get("updated_at"))
            )
            if reference is None:
                continue
            heartbeat = _parse_timestamp(meta.get("heartbeat_at"))
            worker_started = _parse_timestamp(meta.get("worker_started_at"))
            # The most recent proof of life. A worker that started extends the
            # heartbeat; before it starts, the dispatch/decision time is the
            # only clock.
            last_alive = heartbeat or worker_started or reference
            age = (now - last_alive).total_seconds()
            if age <= threshold:
                continue
            execution = str(meta.get("job_execution") or "")
            operation = str(meta.get("job_operation") or "")
            dispatch_result = str(meta.get("dispatch_result") or "unknown")
            dispatch_error = str(meta.get("dispatch_error") or "").strip()
            failure_kind = FAILURE_KIND_DISPATCH_WATCHDOG
            require_no_worker = True
            if worker_started is not None:
                reason = (
                    f"worker stopped heartbeating for more than {int(threshold)}s "
                    f"(last heartbeat {last_alive.isoformat()}, "
                    f"dispatch_result={dispatch_result}"
                    f"{f', job_execution={execution}' if execution else ''})"
                )
                failure_kind = FAILURE_KIND_WORKER_LOST
                require_no_worker = False
            else:
                # Before failing a dispatch that has no worker, ask the platform
                # whether the operation/execution is still pending/starting. A
                # slow cold start (or a busy Job queue) is not a failure; only a
                # terminal operation/execution with no heartbeat, an operation
                # that finished with an error, or the hard ceiling is.
                evidence = self._dispatched_execution_evidence(execution, operation)
                # Persist the resolved Execution resource name (and keep the
                # operation name beside it) so later sweeps skip the extra
                # operation read. A lost CAS is harmless: the next sweep retries.
                if (evidence.execution and evidence.execution != execution) or (
                    evidence.operation and evidence.operation != operation
                ):
                    self._cas_update_metadata(
                        run_id, _remember_dispatch_resources(evidence)
                    )
                    execution = evidence.execution or execution
                    operation = evidence.operation or operation
                execution_terminal = evidence.terminal
                if execution_terminal is False and age <= ceiling:
                    logger.info(
                        "workflow %s execution %s is still starting after %.0fs; "
                        "not failing yet (hard ceiling %.0fs)",
                        run_id,
                        execution or operation or "<unknown>",
                        age,
                        ceiling,
                    )
                    continue
                if execution_terminal is True and evidence.error:
                    # The :run operation itself finished with an error (quota,
                    # bad entrypoint, missing secret). That is a dispatch
                    # failure, retryable, and must not wait for the ceiling.
                    target = operation or execution
                    reason = (
                        "the dispatched Cloud Run operation failed before a "
                        f"worker started ({evidence.error}"
                        f"{f', job_operation={target}' if target else ''}"
                        f"{f', dispatch_error={dispatch_error}' if dispatch_error else ''})"
                    )
                elif execution_terminal is True:
                    reason = (
                        "the dispatched execution finished without a worker "
                        f"heartbeat (dispatch_result={dispatch_result}"
                        f"{f', job_execution={execution}' if execution else ''}"
                        f"{f', dispatch_error={dispatch_error}' if dispatch_error else ''})"
                    )
                elif execution_terminal is None:
                    reason = (
                        f"decision was applied but no worker started within "
                        f"{int(threshold)}s (dispatch_result={dispatch_result}"
                        f"{f', job_execution={execution}' if execution else ''}"
                        f"{f', dispatch_error={dispatch_error}' if dispatch_error else ''})"
                    )
                else:
                    reason = (
                        "decision was applied but no worker started within the "
                        f"{int(ceiling)}s hard ceiling even though the execution "
                        f"never became terminal (dispatch_result={dispatch_result}"
                        f"{f', job_execution={execution}' if execution else ''})"
                    )
            applied = await self._mark_failed(
                run_id,
                {"configurable": {"thread_id": run_id}},
                reason,
                failure_kind=failure_kind,
                require_no_worker=require_no_worker,
            )
            if applied:
                stalled.append(run_id)
        if stalled:
            logger.warning(
                "closed %d stalled workflow run(s): %s", len(stalled), stalled
            )
        return stalled

    async def get_state(self, run_id: str) -> ResearchState:
        """Get the current state of a workflow.

        Raises:
            KeyError: If ``run_id`` is not a tracked workflow.
        """
        await self.expire_stale_leases()
        state, _meta = await self.get_workflow_snapshot(run_id)
        return state

    async def get_workflow_snapshot(
        self, run_id: str
    ) -> tuple[ResearchState, dict]:
        """One metadata read + one checkpoint load for the detail endpoint.

        ``get_state`` used to read metadata through ``_require_workflow``,
        again for the graph state, and again for the status; the detail page
        then read it twice more. This is the single read the API detail path
        needs: the durable row is loaded once (merged with this process's
        copy) and the checkpoint once.
        """
        started = time.perf_counter()
        durable = self._load_metadata(run_id)
        local = self._workflows.get(run_id)
        known = durable is not None or local is not None
        if not known:
            # Unknown to metadata. Check the checkpoint store before touching
            # the graph (which may not exist on a runner built only for the
            # registry guard). A known run skips this, so detail still does
            # exactly one checkpoint load.
            checker = getattr(
                getattr(self, "_checkpointer", None), "has_thread", None
            )
            if checker is not None:
                try:
                    known = bool(checker(run_id))
                except Exception:  # noqa: BLE001 - unknown on a store error
                    known = False
            if not known:
                raise KeyError(f"Workflow {run_id} not found")
        thread_config = {"configurable": {"thread_id": run_id}}
        snapshot = await self._graph.aget_state(thread_config)
        values = dict(snapshot.values)

        if durable is None:
            meta = dict(local or {"run_id": run_id})
        elif local is None:
            meta = dict(durable)
        else:
            meta = {**local, **durable}
            meta.setdefault("run_id", run_id)
        if durable is not None:
            self._run_baselines[run_id] = dict(durable)
        self._workflows[run_id] = meta

        if not values:
            # A run that failed before its first checkpoint has metadata only.
            error = str(meta.get("error") or "")
            state = {
                "run_id": run_id,
                "status": meta.get("status", ""),
                "current_step": meta.get("current_step", ""),
                "created_at": meta.get("created_at", ""),
                "updated_at": meta.get("updated_at", ""),
                "errors": [error] if error else [],
            }
        else:
            state = self._present_state(values, snapshot)
            # Metadata is authoritative while a step is in flight (or
            # terminal). The graph still points at the gate whose decision was
            # just written, so presenting only the checkpoint made a dispatched
            # step look like it was still waiting at the old gate.
            meta_status = str(meta.get("status") or "")
            if meta_status and (
                meta_status == WorkflowStatus.RUNNING.value
                or meta_status in _TERMINAL_STATUSES
            ):
                state["status"] = meta_status
                if meta.get("current_step"):
                    state["current_step"] = str(meta["current_step"])
        logger.info(
            "workflow snapshot %s: one metadata read + one checkpoint load in %.0f ms",
            run_id,
            (time.perf_counter() - started) * 1000,
        )
        return state, meta

    async def get_status(self, run_id: str) -> WorkflowSummary:
        """Get a summary of workflow status.

        ``created_at``/``updated_at`` come from the in-process metadata when
        present and from the durable metadata when this process did not start
        the workflow (a restart or a different Cloud Run instance).
        """
        self._require_workflow(run_id)
        meta = self._metadata(run_id)

        state = await self.get_state(run_id)
        # Metadata is the fallback when the graph has no checkpoint (for
        # example a run that failed before its first write).
        status = state.get("status") or meta.get("status") or "pending"
        return WorkflowSummary(
            run_id=run_id,
            status=WorkflowStatus(status),
            current_step=state.get("current_step") or meta.get("current_step", ""),
            created_at=meta.get("created_at") or state.get("created_at"),
            updated_at=state.get("updated_at") or meta.get("updated_at"),
            total_steps=7,
            completed_steps=self._count_completed_steps(state),
        )

    def list_workflows(self) -> list[dict]:
        """List workflows started by any process, newest first.

        Durable metadata is the base. This process's in-memory copy overlays it
        for runs this process owns (in-request work), but a run handed to a
        background Job is owned by the Job process: its durable copy carries
        the live heartbeat and must not be masked by this process's stale
        creation-time row. A fresh runner over the same store therefore lists
        runs it never started.
        """
        started = time.perf_counter()
        rows = self._merge_snapshot(self._list_metadata())
        logger.info(
            "workflow list: %d run(s) from one metadata query in %.0f ms",
            len(rows),
            (time.perf_counter() - started) * 1000,
        )
        return rows

    def _merge_snapshot(self, metadata: list[dict]) -> list[dict]:
        """Merge a raw metadata listing with this process's copies (no I/O)."""
        runs: dict[str, dict] = {}
        for meta in metadata:
            run_id = meta.get("run_id")
            if run_id:
                runs[str(run_id)] = dict(meta)
        for run_id, local in self._workflows.items():
            durable = runs.get(run_id)
            if durable is None:
                runs[run_id] = dict(local)
                continue
            mode = str(
                durable.get("execution_mode") or local.get("execution_mode") or ""
            )
            runs[run_id] = (
                {**local, **durable} if mode == "job" else {**durable, **local}
            )
        return sorted(
            runs.values(),
            key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""),
            reverse=True,
        )

    def get_last_error(self, run_id: str) -> str:
        """Return the recorded failure message for ``run_id``, or ``""``."""
        return str(self._metadata(run_id).get("error") or "")

    def get_run_metadata(self, run_id: str) -> dict:
        """Return the persisted list/detail metadata for ``run_id``."""
        return dict(self._metadata(run_id))

    async def cancel_workflow(self, run_id: str) -> None:
        """Cancel a running workflow.

        Raises:
            KeyError: If ``run_id`` is not a tracked workflow.
        """
        self._require_workflow(run_id)
        meta = self._merge_metadata(run_id)
        meta.setdefault(
            "created_at", datetime.now(timezone.utc).isoformat()
        )
        meta["status"] = WorkflowStatus.CANCELLED.value
        meta["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._persist_metadata(run_id)

    async def _sync_metadata(self, run_id: str, thread_config: dict) -> None:
        """Sync and persist metadata from the graph state.

        A run started by another instance has no in-memory entry; it is loaded
        from the durable copy (or created) so the update is not dropped.
        """
        state: dict[str, Any] = {}
        try:
            snapshot = await self._graph.aget_state(thread_config)
            state = self._present_state(snapshot.values, snapshot)
        except Exception:  # noqa: BLE001 - metadata must not break a run
            logger.warning("could not read checkpoint state for %s", run_id)
        meta = self._merge_metadata(run_id)
        meta.setdefault(
            "created_at",
            state.get("created_at")
            or datetime.now(timezone.utc).isoformat(),
        )
        if state.get("status"):
            meta["status"] = state["status"]
        if state.get("current_step"):
            meta["current_step"] = state["current_step"]
        errors = state.get("errors") or []
        if errors:
            meta["error"] = str(errors[-1])
        meta["total_steps"] = 7
        meta["completed_steps"] = self._count_completed_steps(state)
        meta["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._persist_metadata(run_id)

    async def _mark_failed(
        self,
        run_id: str,
        thread_config: dict,
        message: str,
        *,
        failure_kind: str = FAILURE_KIND_ERROR,
        require_no_worker: bool = False,
    ) -> bool:
        """Record a terminal failure in both metadata and the checkpoint.

        ``failure_kind`` distinguishes a real error from the recoverable
        dispatch/worker failures a human can retry. ``require_no_worker`` makes
        the write a compare-and-set against the durable row: if a worker started
        after the caller's snapshot, the mutation declines instead of failing a
        live run. Returns whether the failure was recorded.
        """
        state: dict[str, Any] = {}
        try:
            snapshot = await self._graph.aget_state(thread_config)
            state = dict(snapshot.values)
        except Exception:  # noqa: BLE001 - metadata still carries the failure
            logger.warning("could not read checkpoint state for %s", run_id)

        now = datetime.now(timezone.utc).isoformat()
        applied = {"value": False}

        def _mutate(meta: dict) -> dict | None:
            if require_no_worker and meta.get("worker_started_at"):
                # A worker started between the sweep's snapshot and this write;
                # the late worker owns the run now.
                applied["value"] = False
                return None
            step = (
                meta.get("current_step")
                or state.get("current_step")
                or ""
            )
            meta.setdefault("created_at", now)
            meta.update(
                status=WorkflowStatus.FAILED.value,
                current_step=step,
                error=message,
                failure_kind=failure_kind,
                retryable=failure_kind in RETRYABLE_FAILURE_KINDS,
                updated_at=now,
                lease_until="",
            )
            applied["value"] = True
            return meta

        if not self._cas_update_metadata(run_id, _mutate):
            return False

        step = self._workflows.get(run_id, {}).get("current_step") or state.get(
            "current_step", ""
        )
        errors = [str(error) for error in (state.get("errors") or [])]
        if message not in errors:
            errors.append(message)
        state.update(
            run_id=state.get("run_id", run_id),
            status=WorkflowStatus.FAILED.value,
            current_step=step,
            errors=errors,
            updated_at=now,
        )
        try:
            await self._graph.aupdate_state(thread_config, state)
        except Exception:  # noqa: BLE001 - no checkpoint may exist yet
            logger.warning(
                "could not persist failed state for %s; metadata only", run_id
            )
        return applied["value"]

    async def reconcile_stale_runs(self) -> list[str]:
        """Mark runs left ``running`` by a dead process as failed.

        A run is resumable only while its checkpoint has a next node (a human
        gate, or the node that was about to execute). A ``running`` row with no
        resumable checkpoint cannot make progress, so it is closed as failed
        instead of being shown as running forever. A run whose lease expired
        (its background execution died) is closed first.
        """
        await self.expire_stale_leases()
        run_ids: set[str] = set(self._workflows)
        for meta in self._list_metadata():
            if meta.get("run_id"):
                run_ids.add(str(meta["run_id"]))
        lister = getattr(self._checkpointer, "list_thread_ids", None)
        if lister is not None:
            try:
                run_ids.update(lister())
            except Exception:  # noqa: BLE001 - a store listing is best effort
                logger.warning("could not list durable checkpoint threads")

        stale: list[str] = []
        for run_id in run_ids:
            thread_config = {"configurable": {"thread_id": run_id}}
            try:
                snapshot = await self._graph.aget_state(thread_config)
            except Exception:  # noqa: BLE001 - one bad thread must not stop startup
                logger.warning("could not inspect workflow %s", run_id)
                continue
            state = dict(snapshot.values)
            status = state.get("status") or self._workflows.get(run_id, {}).get(
                "status"
            )
            if status != WorkflowStatus.RUNNING.value:
                continue
            if getattr(snapshot, "next", ()):
                # A gate (or the next node) can still resume this run.
                continue
            message = (
                "stale: the process that started this run exited and no "
                "resumable checkpoint exists"
            )
            await self._mark_failed(
                run_id, thread_config, message, failure_kind=FAILURE_KIND_STALE
            )
            stale.append(run_id)
        if stale:
            logger.warning("closed %d stale workflow run(s): %s", len(stale), stale)
        return stale

    @staticmethod
    def _count_completed_steps(state: Mapping[str, Any]) -> int:
        """Count how many workflow steps have completed."""
        count = 0
        if state.get("ranked_problems"):
            count += 1
        if state.get("selected_problem_id"):
            count += 1
        if state.get("proposal"):
            count += 1
        if state.get("proposal_approved"):
            count += 1
        if state.get("evaluation_result"):
            count += 1
        if state.get("evaluation_approved"):
            count += 1
        if state.get("synthesis_report"):
            count += 1
        return count
